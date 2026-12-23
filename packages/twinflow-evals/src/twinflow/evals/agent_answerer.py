"""The agent as an eval answerer, asked about the run each case's truth came from.

    just eval --answerer twinflow.evals.agent_answerer:factory --transport record \\
        --cassette docs/eval/cassettes/local-llama3.1.jsonl

`factory` reads its model from the environment, because the harness calls it
with no arguments:

    TWINFLOW_EVAL_MODEL        local (the default, Ollama on loopback) or hosted
    TWINFLOW_EVAL_MODEL_NAME   llama3.1 for local by default, the hosted default
                               otherwise
    TWINFLOW_OLLAMA_URL        http://localhost:11434 by default
    TWINFLOW_OLLAMA_TIMEOUT_S  600 seconds per local model call by default
    TWINFLOW_EVAL_ROOT         the repository root, . by default

Per case, `AgentAnswerer` rebuilds the case's run from its `RunRef` (the suite
spec, the facility profile, the arrival rate, and the seed), builds the tool
registry over that run with `twinflow.evals.recorded`, and asks the answer
pipeline the case's question, with the run's facts in the planner's prompt. The `Answer` it gets
back is free text with every numeral cited; the scorer needs a typed answer, so
one more structured call reads the text into a form, and the scalar it may pick
is restricted to the numerals the grounding checker already matched. The value
and the unit then come from the cited ledger entry, not from the model.

What the question asks for is read first, from the question alone, in a call
of its own: a number, names in no order, or a ranking. An answer that names
one pallet also states that there is one, and a reader shown that text called
it a number. A reader shown a correct ranking called it a set, and a set of
nothing. So the question decides the form's kind, and the read of the answer
only copies out the numeral or the names: a question for a number is offered
the scalar form alone, a question for names the set, and a question for a
ranking the ranking. A name the answer does not write is refused, so the
reader cannot supply one. When the answer carries a listing, a read of the
question names the listing, and the members come from the listing and not
from a model.

What the harness measures comes off the `Answer` itself:

    grounding               the checker's verdict, pass or refuse, when it ran
    needed_retry            some tool step's first attempt failed
    resolved_after_retry    every such step was resolved by a repair retry
    repair_retries          plan, step, and draft repair retries together
    governed_metric         a successful step read the governed metrics layer
    agreement               samples agreeing over samples, when more than one
                            was drawn; the shipped pipeline draws one, so None
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, ClassVar, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    create_model,
    model_validator,
)

from twinflow.accuracy import ConfidenceSignals
from twinflow.agent import (
    DEFAULT_ANTHROPIC_BASE_URL,
    DEFAULT_HOSTED_MODEL,
    DEFAULT_OLLAMA_BASE_URL,
    DEFAULT_OLLAMA_MODEL,
    DEFAULT_PRICE_BOOK,
    AgentContext,
    AnswerPipeline,
    AnthropicStructuredOutput,
    AutonomyTier,
    ConstraintNotHonored,
    DirectoryArtifactSink,
    HostedConstraintNotHonored,
    HostedModelError,
    NumberCitation,
    OllamaError,
    OllamaStructuredOutput,
    PriceBook,
    StructuredOutputAdapter,
    UsageRelay,
    confidence_signals,
)
from twinflow.agent import Answer as AgentAnswer
from twinflow.evals.answer import EvalAnswer, EvalQuestion
from twinflow.evals.cases import RunRef
from twinflow.evals.recorded import RecordedRun, recorded_registry

MODEL_ENV = "TWINFLOW_EVAL_MODEL"
MODEL_NAME_ENV = "TWINFLOW_EVAL_MODEL_NAME"
OLLAMA_URL_ENV = "TWINFLOW_OLLAMA_URL"
OLLAMA_TIMEOUT_ENV = "TWINFLOW_OLLAMA_TIMEOUT_S"

#: Seconds one local model call may take in an eval run. A CPU-only machine
#: can spend minutes on one planning prompt, and a run stops at the first call
#: that runs past this rather than scoring a timeout as an answer.
EVAL_OLLAMA_TIMEOUT_S = 600.0
ROOT_ENV = "TWINFLOW_EVAL_ROOT"

#: Relative tolerance for finding the ledger entry behind a cited numeral. The
#: grounding checker's default match tolerance, so a numeral it accepted as a
#: rounding of a value is found here as that value.
CITATION_REL_TOL = Decimal("0.005")


def model_adapter(
    model: Literal["local", "hosted"],
    model_name: str | None = None,
    *,
    ollama_url: str = DEFAULT_OLLAMA_BASE_URL,
    ollama_timeout_s: float | None = None,
    hosted_url: str = DEFAULT_ANTHROPIC_BASE_URL,
    usage: UsageRelay | None = None,
) -> tuple[StructuredOutputAdapter, str]:
    """The structured-output adapter for a model path, and the label answers carry."""
    if model == "hosted":
        name = model_name or DEFAULT_HOSTED_MODEL
        hosted = AnthropicStructuredOutput(model_name=name, base_url=hosted_url, on_usage=usage)
        return hosted, f"hosted:{name}"
    name = model_name or DEFAULT_OLLAMA_MODEL
    if ollama_timeout_s is None:
        local = OllamaStructuredOutput(model_name=name, base_url=ollama_url)
    else:
        local = OllamaStructuredOutput(
            model_name=name, base_url=ollama_url, timeout_s=ollama_timeout_s
        )
    return local, f"local:{name}"


#: The most names one listed form holds. An answer writes out no list longer
#: than the agent's `INLINE_LIST_LIMIT`, and a longer one rides as a listing,
#: so this holds two written-out lists with room to spare.
LISTED_FORM_CAP = 64


class _Listed(BaseModel):
    """The base of a listed form: the names an answer lists, under one kind.

    `listed_form` binds the kinds a read may pick, whether the list may be
    empty, and the answer text every name is held to.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    #: The answer's text. A name it does not write is not the answer's.
    written: ClassVar[str] = ""
    #: Whether a set may hold no name. A ranking never may.
    may_be_empty: ClassVar[bool] = False

    kind: str
    items: tuple[str, ...] = Field(max_length=LISTED_FORM_CAP)

    @model_validator(mode="after")
    def _the_answer_writes_every_name(self) -> Self:
        if not self.items and (self.kind == "ranking" or not self.may_be_empty):
            raise ValueError(f"a {self.kind} of this answer lists at least one name")
        absent = [item for item in self.items if item not in self.written]
        if absent:
            listed = ", ".join(repr(item) for item in absent[:3])
            nothing = (
                " When the answer names nothing, items is an empty list."
                if self.may_be_empty and self.kind != "ranking"
                else ""
            )
            raise ValueError(
                f"the answer does not write {listed}: copy each name or id exactly as the "
                f"answer writes it, and write no other item.{nothing}"
            )
        return self


def listed_form(
    answer: AgentAnswer, kinds: tuple[str, ...], *, may_be_empty: bool = False
) -> type[BaseModel]:
    """A listed form of `answer`: a ranking, a set, or either, as `kinds` says.

    An answer that says nothing matched is an answer, and a form that could
    not hold it would be read as a number or not at all. So a set may be empty
    when `may_be_empty`, which a caller passes only for an answer that
    `may_name_nothing`. Each name is held to the answer's text: a reader shown
    an answer that stated a count and wrote no id filled the list with ids of
    its own.
    """
    model = create_model(
        "ListedForm",
        __base__=_Listed,
        kind=(Literal[kinds], ...),  # ty: ignore[invalid-type-form]
    )
    model.written = answer.text or ""
    model.may_be_empty = may_be_empty
    return model


#: What a question asks for, as a read of the question alone says it.
ASKS_FOR_NUMBER = "a number"
ASKS_FOR_NAMES = "names or ids"
ASKS_FOR_RANKING = "a ranking"


class _AttachedForm(BaseModel):
    """The answer is the members of a listing it carries. Scored as a set: no
    case ranks more names than an answer writes out."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["listing"] = "listing"
    listing: str


def listing_read_model(answer: AgentAnswer) -> type[BaseModel]:
    """What the question asks for, and the listing that holds it.

    `listing` is a literal over the listings the answer carries, so the read
    points at one and copies none of its members.
    """
    names = tuple(listing.name for listing in answer.listings)
    return create_model(
        "ListingRead",
        __config__=ConfigDict(extra="forbid", frozen=True),
        asks_for=(Literal["a number", "names or ids"], ...),
        listing=(Literal[names], ...),  # ty: ignore[invalid-type-form]
    )


def listing_read_prompt(answer: AgentAnswer) -> str:
    """The question and the listings, and not the answer's text.

    The text of an answer that carries a listing states the count, whether the
    question asked how many or which ones. A reader shown that text called
    every such answer a number, so this read is of the question alone.
    """
    lines = "\n".join(
        f"  {listing.name}: {len(listing.items)} items, first {listing.items[0]}, "
        f"last {listing.items[-1]}"
        for listing in answer.listings
    )
    return (
        "Below is a question about a warehouse digital twin. Its answer came with a list "
        "attached, too long to write out. Say what the question asks for, and name the "
        "attached listing that holds it. Do not answer the question.\n\n"
        f"Question: {answer.question}\n\n"
        f"Listings attached to the answer:\n{lines}\n\n"
        f"asks_for {ASKS_FOR_NUMBER}: the question asks how many, how much, or for another "
        f"single figure. asks_for {ASKS_FOR_NAMES}: the question asks which ones, or for a "
        "list of names or ids."
    )


def cited_numerals(answer: AgentAnswer) -> tuple[str, ...]:
    """The numerals of an answer that a tool result grounds, as the answer
    writes them. A numeral the grounding check let through as an echo of the
    question cites no result, and it is not the answer to anything."""
    return tuple(
        dict.fromkeys(n.text for n in answer.numbers if n.value is not None and n.result_ids)
    )


def may_name_nothing(answer: AgentAnswer) -> bool:
    """Whether the answer can be read as an empty set.

    An answer that says nothing matched cites no figure, or cites a zero. An
    answer that cites a figure other than zero states that figure, and a
    reader offered the empty set for one called a processing time no names
    at all.

    A bare count above zero rules the empty set out as well, whatever admitted
    it. An agent whose result held no pallet wrote that 45 pallets were open,
    with the 45 echoed from the question's arrival rate, and a reader offered
    the empty set read that answer as no pallet at all. A numeral with a unit,
    such as the hours of the shift, is not a count of what the answer names.
    """
    for number in answer.numbers:
        if number.value is None or Decimal(str(number.value)) == 0:
            continue
        if number.result_ids or (number.kind == "quantity" and number.unit is None):
            return False
    return True


class QuestionRead(BaseModel):
    """What a question asks for, read from the question alone."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    asks_for: Literal["a number", "names or ids", "a ranking"]


def question_read_prompt(question: str) -> str:
    """The question, and neither the answer nor its results.

    An answer that names one pallet also states that there is one, and a
    reader shown that text called the answer a number. What a question asks
    for is in the question, so this read is of the question alone.
    """
    return (
        "Below is a question about a warehouse digital twin. Say what the question asks "
        "for. Do not answer the question.\n\n"
        f"Question: {question}\n\n"
        f"asks_for {ASKS_FOR_NUMBER}: the question asks how many, how much, or for another "
        "single figure. A question that tells you to find a thing and then asks for a figure "
        f"about it asks for a number. asks_for {ASKS_FOR_RANKING}: the question tells you to "
        "rank, sort, or order names or ids, so their order is part of the answer. asks_for "
        f"{ASKS_FOR_NAMES}: the last thing the question asks for is which ones, or a list of "
        "names or ids, and it asks for no order."
    )


def answer_form_model(answer: AgentAnswer, *, asked: str | None = None) -> type[BaseModel]:
    """The schema of the form read off one answer.

    `asked` is what a read of the question says it asks for, and it decides
    the kind. For `ASKS_FOR_RANKING` the form is a ranking, and for
    `ASKS_FOR_NAMES` a set: a count the answer states beside the names is then
    not the answer, and the reader does not pick between a ranking and a set.
    For `ASKS_FOR_NUMBER` the form is a scalar when the answer cites a
    numeral. With `asked` None, the read failed or was not made, and the form
    is a union of the shapes the answer can take.

    A scalar form holds `number`, a literal over the numerals the answer
    cites, so the model points at a grounded numeral and cannot write a new
    one or leave it out. With no numeral cited, the scalar shape does not
    exist. A listed form holds its items, each one a name the answer writes,
    and holds none only for an answer that `may_name_nothing`.

    The shapes sit under one `form` key because every adapter wants an object
    at the top of the schema.
    """
    texts = cited_numerals(answer)
    empty = may_name_nothing(answer)
    shape: Any
    if asked == ASKS_FOR_RANKING:
        shape = listed_form(answer, ("ranking",))
    elif asked == ASKS_FOR_NAMES:
        shape = listed_form(answer, ("set",), may_be_empty=empty)
    else:
        shape = listed_form(answer, ("ranking", "set"), may_be_empty=empty)
        if texts:
            scalar = create_model(
                "_ScalarForm",
                __config__=ConfigDict(extra="forbid", frozen=True),
                kind=(Literal["scalar"], ...),
                number=(Literal[texts], ...),  # ty: ignore[invalid-type-form]
            )
            shape = scalar if asked == ASKS_FOR_NUMBER else scalar | shape
    return create_model(
        "AnswerForm",
        __config__=ConfigDict(extra="forbid", frozen=True),
        form=(shape, ...),
    )


def answer_form_prompt(question: str, answer: AgentAnswer, *, asked: str | None = None) -> str:
    texts = cited_numerals(answer)
    numerals = ", ".join(repr(text) for text in texts) or "none"
    scalar = (
        "kind scalar: the answer is one number; put in number the numeral, as written "
        "in the answer, that answers the question. "
    )
    ranking = "kind ranking: put the ranked names in items, first to last, in the answer's order. "
    members = "kind set: put the members in items. "
    nothing = (
        "When the question asks which ones and the answer says there are none, kind is "
        "set and items is empty. "
        if may_name_nothing(answer)
        else ""
    )
    if asked == ASKS_FOR_RANKING:
        kinds = (
            "The question asks for a ranking, so the answer is a ranking, and a count it "
            f"states is not the answer. {ranking}"
        )
    elif asked == ASKS_FOR_NAMES:
        kinds = (
            "The question asks for names or ids, so the answer is a set, and a count it "
            f"states is not the answer. {members}{nothing}"
        )
    elif asked == ASKS_FOR_NUMBER and texts:
        kinds = f"The question asks for a number. {scalar}"
    else:
        kinds = f"{scalar}{ranking}{members}{nothing}"
    return (
        "Below is a question about a warehouse digital twin and the answer an agent gave "
        "from its tool results. Say which form the answer takes and copy it out. Do not "
        "answer the question yourself and do not change the answer.\n\n"
        f"Question: {question}\n\n"
        f"Answer: {answer.text}\n\n"
        f"Numerals cited in the answer: {numerals}\n\n"
        f"{kinds}Copy names and ids exactly as the answer writes them, and write no "
        "other item."
    )


def eval_signals(answer: AgentAnswer) -> ConfidenceSignals:
    """`AnswerSignals` as the accuracy stack's `ConfidenceSignals`.

    The agent's own `confidence_signals`, so the confidence a run is scored
    with is the one `CalibratedAbstention` holds an answer to.
    """
    return confidence_signals(answer.confidence)


def retry_facts(answer: AgentAnswer) -> tuple[bool | None, bool | None]:
    """`needed_retry` and `resolved_after_retry`, from `Answer.retry_resolution()`.

    None for both when no tool step ran, because no verification loop ran.
    """
    if not answer.tool_calls:
        return None, None
    counts = answer.retry_resolution()
    needed = counts.needed > 0
    return needed, (counts.resolved == counts.needed) if needed else False


def to_eval_answer(answer: AgentAnswer, form: Any) -> EvalAnswer:
    """The harness's typed answer from the pipeline's `Answer` and the form read off it.

    `form` None means the answer abstained, or its text could not be read into
    a form; both report as an abstention with the reason.
    """
    needed, resolved = retry_facts(answer)
    common: dict[str, Any] = {
        "signals": eval_signals(answer),
        "needed_retry": needed,
        "resolved_after_retry": resolved,
        "cost_usd": None if answer.cost is None else float(answer.cost.usd_modeled),
        "model_id": answer.model,
        "answer_text": answer.text,
    }
    if answer.abstained:
        return EvalAnswer(
            kind="abstain",
            abstain_reason=f"{answer.abstain_reason}: {answer.abstain_detail}",
            **common,
        )
    if form is None:
        return EvalAnswer(
            kind="abstain",
            abstain_reason="unreadable: the answer text could not be read into a scored form",
            **common,
        )
    kind = str(form.kind)
    if kind == "scalar":
        citation = _citation(answer, str(form.number))
        value = Decimal(str(citation.value))
        return EvalAnswer(
            kind="scalar",
            value=float(value),
            unit=_ledger_unit(answer, citation, value) or citation.unit,
            **common,
        )
    if kind == "listing":
        held = next(listing for listing in answer.listings if listing.name == form.listing)
        return EvalAnswer(kind="set", items=held.items, **common)
    items = tuple(str(i) for i in form.items)
    if kind == "ranking":
        return EvalAnswer(kind="ranking", items=items, **common)
    return EvalAnswer(kind="set", items=items, **common)


def _citation(answer: AgentAnswer, text: str) -> NumberCitation:
    return next(n for n in answer.numbers if n.text == text and n.value is not None)


def _ledger_unit(answer: AgentAnswer, citation: NumberCitation, value: Decimal) -> str | None:
    """The unit of the ledger value the citation matched, closest value first."""
    cited = set(citation.result_ids)
    best: tuple[Decimal, str] | None = None
    for entry in answer.trace:
        if entry.get("result_id") not in cited:
            continue
        for numeral in entry.get("numerals") or ():
            unit = numeral.get("unit")
            if unit is None:
                continue
            try:
                held = Decimal(str(numeral["value"]))
            except (InvalidOperation, KeyError):
                continue
            gap = abs(held - value)
            if gap <= abs(held) * CITATION_REL_TOL and (best is None or gap < best[0]):
                best = (gap, str(unit))
    return None if best is None else best[1]


class AgentAnswerer:
    """The answer pipeline over a recorded run, as an eval `Answerer`.

    One registry and one pipeline per run, built the first time a case about
    that run is asked and reused for the rest. `adapter` owns the model call,
    as `AnswerPipeline` requires.
    """

    def __init__(
        self,
        adapter: StructuredOutputAdapter,
        *,
        root: Path | str = ".",
        model_label: str = "injected",
        artifacts_dir: Path | str | None = None,
        usage: UsageRelay | None = None,
        tier: AutonomyTier = AutonomyTier.L1,
        max_repair_retries: int = 2,
        max_schema_retries: int = 2,
        price_book: PriceBook | None = None,
        context: AgentContext | None = None,
    ) -> None:
        self._adapter = adapter
        self._context = context
        self._root = Path(root)
        self._label = model_label
        self._artifacts = Path(
            artifacts_dir
            if artifacts_dir is not None
            else tempfile.mkdtemp(prefix="twinflow-eval-artifacts-")
        )
        self._usage = usage
        self._tier = tier
        self._max_repair_retries = max_repair_retries
        self._max_schema_retries = max_schema_retries
        self._price_book = price_book or PriceBook.load(self._root / DEFAULT_PRICE_BOOK)
        self._runs: dict[RunRef, tuple[RecordedRun, AnswerPipeline]] = {}

    def pipeline_for(self, ref: RunRef) -> tuple[RecordedRun, AnswerPipeline]:
        if ref not in self._runs:
            recorded = RecordedRun.for_ref(self._root, ref)
            sink = DirectoryArtifactSink(self._artifacts / f"{ref.variant}-{ref.seed}")
            pipeline = AnswerPipeline(
                registry=recorded_registry(recorded, artifacts=sink),
                adapter=self._adapter,
                tier=self._tier,
                model_label=self._label,
                max_repair_retries=self._max_repair_retries,
                max_schema_retries=self._max_schema_retries,
                price_book=self._price_book,
                usage=self._usage,
                context=self._context,
                run=recorded.run_context(),
            )
            self._runs[ref] = (recorded, pipeline)
        return self._runs[ref]

    def ask(self, ref: RunRef, question: str) -> AgentAnswer:
        """The pipeline's `Answer` to `question` about the run `ref` names."""
        _recorded, pipeline = self.pipeline_for(ref)
        return pipeline.ask(question.strip())

    def answer(self, question: EvalQuestion) -> EvalAnswer:
        answer = self.ask(question.run, question.question)
        return to_eval_answer(answer, None if answer.abstained else self._form(answer))

    def _form(self, answer: AgentAnswer) -> BaseModel | None:
        if answer.listings:
            attached = self._listing(answer)
            if attached is not None:
                return attached
        asked = None if answer.listings else self._asked(answer.question)
        model = answer_form_model(answer, asked=asked)
        prompt = answer_form_prompt(answer.question, answer, asked=asked)

        def emit(feedback: str | None) -> str:
            if feedback is None:
                return prompt
            return f"{prompt}\n\nYour previous emission was rejected. {feedback}"

        try:
            read = self._adapter.structured(model, emit, max_retries=self._max_schema_retries)
        except (ValidationError, ConstraintNotHonored, HostedConstraintNotHonored):
            return None
        return getattr(read, "form", None)

    def _asked(self, question: str) -> str | None:
        """What the question asks for, read from the question alone: a number,
        names or ids, or a ranking. None when the read fails: the answer is
        then read with every shape offered."""
        prompt = question_read_prompt(question)

        def emit(feedback: str | None) -> str:
            if feedback is None:
                return prompt
            return f"{prompt}\n\nYour previous emission was rejected. {feedback}"

        try:
            read = self._adapter.structured(
                QuestionRead, emit, max_retries=self._max_schema_retries
            )
        except (ValidationError, ConstraintNotHonored, HostedConstraintNotHonored):
            return None
        asked = getattr(read, "asks_for", None)
        return None if asked is None else str(asked)

    def _listing(self, answer: AgentAnswer) -> BaseModel | None:
        """The listing that answers the question, when the question asks for
        names or ids. None when it asks for a number, or the read fails: the
        answer's text is then read as any other."""
        prompt = listing_read_prompt(answer)

        def emit(feedback: str | None) -> str:
            if feedback is None:
                return prompt
            return f"{prompt}\n\nYour previous emission was rejected. {feedback}"

        try:
            read = self._adapter.structured(
                listing_read_model(answer), emit, max_retries=self._max_schema_retries
            )
        except (ValidationError, ConstraintNotHonored, HostedConstraintNotHonored):
            return None
        if getattr(read, "asks_for", None) != ASKS_FOR_NAMES:
            return None
        return _AttachedForm(listing=str(getattr(read, "listing", "")))


def _timeout_from(env: Mapping[str, str]) -> float:

    raw = env.get(OLLAMA_TIMEOUT_ENV)
    if not raw:
        return EVAL_OLLAMA_TIMEOUT_S
    try:
        seconds = float(raw)
    except ValueError:
        raise ValueError(f"{OLLAMA_TIMEOUT_ENV} is a number of seconds, not {raw!r}") from None
    if seconds <= 0:
        raise ValueError(f"{OLLAMA_TIMEOUT_ENV} is a positive number of seconds, not {raw!r}")
    return seconds


def factory(environ: Mapping[str, str] | None = None) -> AgentAnswerer:
    """The `--answerer` factory: the agent over each case's run, model from the env."""
    env = os.environ if environ is None else environ
    model = env.get(MODEL_ENV, "local")
    if model not in ("local", "hosted"):
        raise ValueError(f"{MODEL_ENV} is local or hosted, not {model!r}")
    usage = UsageRelay()
    adapter, label = model_adapter(
        "hosted" if model == "hosted" else "local",
        env.get(MODEL_NAME_ENV) or None,
        ollama_url=env.get(OLLAMA_URL_ENV) or DEFAULT_OLLAMA_BASE_URL,
        ollama_timeout_s=_timeout_from(env),
        usage=usage,
    )
    return AgentAnswerer(
        adapter,
        root=env.get(ROOT_ENV) or ".",
        model_label=label,
        usage=usage,
        context=AgentContext.load(),
    )


def ask_recorded_run(
    root: Path | str,
    *,
    variant: str,
    seed: int,
    question: str,
    model: Literal["local", "hosted"] = "local",
    model_name: str | None = None,
    ollama_url: str | None = None,
    artifacts_dir: Path | str | None = None,
    adapter: StructuredOutputAdapter | None = None,
) -> tuple[int, str]:
    """`twinflow-evals ask`: the exit status and the `Answer` JSON for one question.

    `adapter` replaces the model, which is how a test drives this without one.
    """
    recorded = RecordedRun.record(root, variant=variant, seed=seed)
    usage = UsageRelay()
    label = "injected"
    if adapter is None:
        adapter, label = model_adapter(
            model, model_name, ollama_url=ollama_url or DEFAULT_OLLAMA_BASE_URL, usage=usage
        )
    answerer = AgentAnswerer(
        adapter, root=root, model_label=label, artifacts_dir=artifacts_dir, usage=usage
    )
    try:
        answer = answerer.ask(recorded.ref, question)
    except (OllamaError, HostedModelError) as error:
        return 4, f"{type(error).__name__}: {error}"
    text = json.dumps(answer.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return (5 if answer.abstained else 0), text
