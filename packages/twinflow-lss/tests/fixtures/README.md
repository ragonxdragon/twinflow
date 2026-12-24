---
title: twinflow-lss reference fixtures
description: Where every reference dataset and every transcribed reference value in the twinflow-lss validation tests came from, with the checksum of each file as downloaded.
topic_type: reference
audience: contributors
---

# twinflow-lss reference fixtures

The validation tests check this package against published reference values. This
file records where each input came from, so a reviewer can fetch the same bytes
and compare. Every file under this directory is byte-identical to its download,
carriage returns included, and `.gitattributes` marks the directory `-text` so
git keeps it that way.

## NIST Statistical Reference Datasets

The StRD are NIST Standard Reference Database 140, a US Government work in the
public domain, published at <https://www.itl.nist.gov/div898/strd/>. That host
was not reachable from the environment that built these fixtures, so the files
come from a GitHub mirror, `oysteinm/nist`, branch `main`, retrieved on
2026-12-16 from
`https://raw.githubusercontent.com/oysteinm/nist/main/data/nist/<collection>/<name>.dat`,
with `<collection>` one of `univ`, `anova`, and `lls`.

A mirror is only as good as its agreement with an independent copy, so each file
was compared byte for byte, after stripping carriage returns, against a second
source:

- NumAcc1 to NumAcc4, PiDigits, NoInt1, NoInt2, Filip, and Wampler3 to Wampler5
  match `usnistgov/dataplot`, NIST's own Dataplot repository, under `lib/data/`.
- All 11 analysis of variance files match the copies SciPy ships for its own
  tests, `scipy/scipy`, branch `main`, under `scipy/stats/tests/data/nist_anova/`.
- All 11 linear regression files match `mathnet/mathnet-numerics`, branch
  `master`, under `data/NIST/`.
- Lottery, Lew, Mavro, and Michelso have no second copy in StRD format. The
  Dataplot repository carries the same observations in Dataplot's own format,
  without the certified values.

The 14 nonlinear regression files under `strd/nonlinear/` come from NIST
itself. The host answered on 2026-12-24, and each file was retrieved that day
from `https://www.itl.nist.gov/div898/strd/nls/data/LINKS/DATA/<name>.dat`.
They were not compared against a second copy.

| File                            | sha256                                                             |
| ------------------------------- | ------------------------------------------------------------------ |
| `strd/univariate/Lew.dat`       | `081b231f686d01fa00247b8072909206947c8321bd62e060d9aaae5f4866c44e` |
| `strd/univariate/Lottery.dat`   | `956cb33392ee28683aa7978326fc356d1461e4a3b0e5a69d317fd481d02d6255` |
| `strd/univariate/Mavro.dat`     | `6b967538d6a607fdf30df054c6fbf4ca6bfb4fa6dc2ecbe613d4f93237a0b1dd` |
| `strd/univariate/Michelso.dat`  | `68cad435641539ca020adafb4c9a6b7fcc4fefe1d6ab8f2af8fb858d4f1b12ab` |
| `strd/univariate/NumAcc1.dat`   | `ce7c7a0fc6d7cedd0d5e1f9911afb9337544be6836730beb9968ca0a4571d375` |
| `strd/univariate/NumAcc2.dat`   | `5be29522dfbe299541f0ec98ec1c22a51a5587bf06561ba21a92c209fb7ef0f9` |
| `strd/univariate/NumAcc3.dat`   | `66df1b96596735936f37fd889e7c1c6ce998eb2b523bfc46c98ec1737e992aec` |
| `strd/univariate/NumAcc4.dat`   | `ca310dc767f5130f980f8280bbe69e26ba414a4d85a89fc11b6c767b828e5fe4` |
| `strd/univariate/PiDigits.dat`  | `e9421a2f4c0a31c505099332b4d22e507e808953c3c57bddae9226f25587d7d2` |
| `strd/anova/AtmWtAg.dat`        | `5a1083c9062d3966f244bffa376fc9b033244abf86a0d0dd016af39cd71fb8a7` |
| `strd/anova/SiRstv.dat`         | `5a4f02d7f256e18c30dcad1b81e0260bb810b5ac113f6107e06dee168d07663e` |
| `strd/anova/SmLs01.dat`         | `ad28cac0d4fb79ffea2522b55349083bdea10f12a6f8c46cfbabcccdb4d6b896` |
| `strd/anova/SmLs02.dat`         | `708e32eaf36769abe7533e7dcd1b6dc67091b60df938dd37c4f0e65660ef7b0b` |
| `strd/anova/SmLs03.dat`         | `e18404d0628b78670580b230a3a3b6cd997d959d00f92a2883a4da942b19377a` |
| `strd/anova/SmLs04.dat`         | `1308eb1581f28ce6c9de4ca9520fcc729f916c34f1f9dee10fb6e6581e5b4ce7` |
| `strd/anova/SmLs05.dat`         | `7b1333e6e56ced74145096df774cfb1f6305213cb28f9a8222c418ca85d0c296` |
| `strd/anova/SmLs06.dat`         | `0c0f09a2df05f2e9db5324a6aaeed85647651e874e9f5c3892b8f29fc4a200f7` |
| `strd/anova/SmLs07.dat`         | `fd95c510aa8b3ce7f67ddd32846ccead7d9abae441790336c6fb0fcb0ae3558f` |
| `strd/anova/SmLs08.dat`         | `87dd38dfffeb65d39dbe3e8ba73bd16644fc396c1aad03fc0295225f3ba6aef9` |
| `strd/anova/SmLs09.dat`         | `f4688c5a0d5690fc86fa27e0c5a265eef0b24641e74af27aa72d9615084dd13f` |
| `strd/regression/Filip.dat`     | `403b34689e401d915cb28bd69311d3ca5c3007d88d3b670b00e3203042315072` |
| `strd/regression/Longley.dat`   | `fc4b0c824f8f0b834eb8e7d1c4c7e0b3cebdd7987bcb085e8f5e1007582480ea` |
| `strd/regression/NoInt1.dat`    | `d8234c428dedaa9de23b67df7d04aeee83befae73ceb6b38321b224955a9b667` |
| `strd/regression/NoInt2.dat`    | `a71c2810b1edcef8fec6b864c20c5f9d9908e530282a174772ce610999ca7c69` |
| `strd/regression/Norris.dat`    | `5ab6906c68a9c4b2eb1661c0cd7d2a09f5a469a6d4e05b6b691f190f5f7b944f` |
| `strd/regression/Pontius.dat`   | `de60baa5dc66fd804f9316f895bc5aa2b8f791c09d1ecc1ec39f8b199b8c15c7` |
| `strd/regression/Wampler1.dat`  | `8bcd6f00dbe8c307ebc5c971e12b950eb3cdb75afbc2b38573082b5fcb0d7fbc` |
| `strd/regression/Wampler2.dat`  | `01ba5f08b5b9f84431f3754216e006939a80264a1caa69fe08b3cbc543f9ee3e` |
| `strd/regression/Wampler3.dat`  | `c5b025f6ebf0365de92d80e478ad826b01a6dfdafb71964ea8bae7eec993ce53` |
| `strd/regression/Wampler4.dat`  | `dcff32075a52ecf31af70dad340776237544b1a29b5034a40f8b3e6b607cf9c1` |
| `strd/regression/Wampler5.dat`  | `c4e260a6638db61287bfea75a2dd3b324c86c5d40931ddc6d8fab0c0305ffa39` |
| `strd/nonlinear/Misra1a.dat`    | `9d3194d537d9a6bbf92eb819504070923a1885d0191f40b6b3aaeedd130b98e2` |
| `strd/nonlinear/Chwirut1.dat`   | `d9a055dfe5af71a8754c00f073ef00f8fed2e3fd1c6fd20cea8fd62d7cc3ed84` |
| `strd/nonlinear/Chwirut2.dat`   | `c37e5522a34f9a57e18d7d10f8736202eabc0c33b8e7ad0010e618db04b57411` |
| `strd/nonlinear/Gauss1.dat`     | `20d0b85ffc73681ce9bdd69c566e53969a65e0e2192c3de16ad4a1dcfdca6c27` |
| `strd/nonlinear/Gauss2.dat`     | `24fe86801c35c4f86140cced68894e31d73b6ed5738cf698474144f94bae3640` |
| `strd/nonlinear/Gauss3.dat`     | `24842a9e795db59c2c6cbc4c11047f90faedad014f8146faa6b5555259958d6d` |
| `strd/nonlinear/Thurber.dat`    | `806b8d00a5365eff907561db796fec3af8a26a5f353297d4311fd46ed5b0146f` |
| `strd/nonlinear/BoxBOD.dat`     | `fc44fbed04e3be16df6498e722d4c8aedfd0af210110bc396d9f99acecd77e21` |
| `strd/nonlinear/Rat42.dat`      | `fc97dd1f94fbcb381495065a053e279f23588a9ceb243276f2a2c36c8225985b` |
| `strd/nonlinear/Rat43.dat`      | `36f08908d0f09b1d075e3701ca567701535c58ac0d795ff68fb3c04e172c2c5d` |
| `strd/nonlinear/MGH09.dat`      | `6419da83fd9ab34615769413dc2a6d35b11372f512a9401628a1565067c51d10` |
| `strd/nonlinear/MGH10.dat`      | `a0eb140580fdd6dcf6fba2cbbd81afa598c5226f1e6d702d1313c72a7a6e6fb4` |
| `strd/nonlinear/Bennett5.dat`   | `b34d160605b959c301d13aac6627b693743d32ad98a6c4f830a3f728cdff0f52` |
| `strd/nonlinear/Eckerle4.dat`   | `8ec2133b29a0a7cecbfccd51f7c61ee432f73c460bf5ce7106d672642e57a61e` |

## The e-Handbook dataset

`handbook/AUTO83B.DAT` is the dataset the NIST/SEMATECH e-Handbook of Statistical
Methods, section 1.3.5.3, runs its two-sample t example on. It comes from
`usnistgov/dataplot`, branch `master`, `lib/data/AUTO83B.DAT`, retrieved on
2026-12-16, sha256
`2f6f0df09b1736060ba4055dd0507a2f23e1c83c6ccb8f85ef577d6e173c1f0b`.

## Values transcribed from the e-Handbook

The e-Handbook is a US Government work in the public domain, published at
<https://www.itl.nist.gov/div898/handbook/>. That host was not reachable either,
so the pages were read from an HTTrack mirror of it, `BRICOMATA/Bricomata_`,
branch `master`, under `Dataplot/doc/handbook/`, whose files carry the header
comment `Mirrored from www.itl.nist.gov/div898/handbook/ ... by HTTrack Website
Copier/3.x, 17 Feb 2017`. The pages were retrieved on 2026-12-16. Each test
transcribes the printed values it checks and cites the section in its
docstring; the pages themselves are not redistributed.

| Section  | Mirror file                    | sha256 of the page as read                                         |
| -------- | ------------------------------ | ------------------------------------------------------------------ |
| 1.3.5.3  | `eda/section3/eda353.html`     | `e28882b0c7fc4433c2b5d3393f1dfe17fd2c3ee94e8549e4bd586e4df2f1fcad` |
| 6.1.6    | `pmc/section1/pmc16.html`      | `eb475ba244a6d6dfb0d129be4cd8b00c7d958d7bd110fb9982d7a081acf43081` |
| 6.3.2.1  | `pmc/section3/pmc321.html`     | `0ef87a7ecbbb29a82931c2d1764857d85c0e603f6296c0984eb2472027a55942` |
| 6.3.2.2  | `pmc/section3/pmc322.html`     | `42fc3598178e379c45c5dfe5a2f64638e7f683de0cbe7a127b75379b9be95302` |
| 6.3.2.4  | `pmc/section3/pmc324.html`     | `f2d3299584c558688d1be3fcf8bd4c287c3069650d89ca3f8b3e103ef5ba0679` |
| 6.3.3.2  | `pmc/section3/pmc332.html`     | `3a403091973e08110e7f2a8fc214cfc53ca83a214235a0814dc6b2da0b610f02` |

## The gage study measurement record

`gage_sim_001_measured.json` is not a reference. It is the published outcome of
gate VAL-GATE-SIM-001: the coverage counts, the null-model counts, and the
seed-to-seed spread the gate measures over its 100 seeds. The test regenerates
every figure and fails when the committed record and a fresh run disagree, so the
published numbers are always the numbers the code produces.
