"""Unrelated failures that grow a store of the evaluation, generated with a fixed seed.

``letters`` are random letter words, which make every real word rare. ``tools`` are failures of
the tools the sets use, in other files: they share the tools' own sentences with a query."""

import random
import string
from collections.abc import Iterator

NOUNS = """account address alert archive asset audit avatar badge banner batch billing booking branch budget bundle
calendar campaign catalogue category channel client cluster comment config contact coupon credit currency customer
dashboard delivery device digest discount document draft editor email event export feature feed filter folder form
gateway gift group guest history image import inbox index inventory invoice item job journal label language layout
ledger license list location login mailbox market media member menu message metric mobile module monitor network note
notice offer order organisation page parcel parser partner payment permission photo plan player policy portal
preference price printer product profile project promotion quota quote rating receipt record refund region reminder
renderer report request reservation return review reward role route rule sale schedule search section segment sensor
session setting shipment signup snapshot stock storage store stream subscription supplier survey tag task team
template tenant theme ticket timeline token topic tracker transfer translation upload usage user vendor video view
voucher wallet warehouse webhook widget window workflow workspace""".split()
VERBS = """adds applies archives builds cancels checks clears closes counts creates deletes drops expires fetches
filters formats groups hides ignores keeps limits links loads locks marks merges moves opens parses pauses prints
publishes reads rejects removes renames renders resets resizes restores retries returns rotates saves selects sends
shows skips sorts splits starts stops stores syncs totals trims updates validates writes""".split()
ADJECTIVES = """active archived blank broken closed daily deleted disabled duplicate empty expired external failed first
foreign hidden inactive invalid large last late local locked long missing monthly nested new old open optional
partial pending private public remote shared short stale unknown unused weekly""".split()
VALUES = "None True False 'draft' 'open' 'EUR' 'en' [] {} 200 404 409 500 12 7 0".split()
CLOSING = "##[error]Process completed with exit code 1."
ERRORS = "ValueError TypeError KeyError AttributeError RuntimeError LookupError PermissionError TimeoutError".split()
FAILURES = [
    (
        "ci.yml",
        "unit",
        "Run pytest",
        [
            "E   AssertionError: assert {v} == {w}",
            "FAILED tests/test_{n}s.py::test_{a}_{n}_{b}_{m} - AssertionError: assert {v} == {w}",
        ],
    ),
    (
        "ci.yml",
        "unit",
        "Run pytest",
        [
            "E   {x}: {a} {n} has no {m}",
            "FAILED tests/test_{n}s.py::test_{n}_{b}_{m} - {x}: {a} {n} has no {m}",
        ],
    ),
    (
        "ci.yml",
        "integration",
        "pytest integration",
        [
            "E   {x}: the {n} service did not answer",
            "ERROR tests/integration/test_{n}_{m}.py::test_{b}_{a}_{m}",
        ],
    ),
    (
        "web.yml",
        "typecheck",
        "tsc",
        [
            "src/{n}/{m}.ts({k},7): error TS2339: Property '{o}' does not exist on type '{N}'.",
            "src/{n}/{o}.tsx({k},3): error TS2322: Type 'string' is not assignable to type '{M}'.",
        ],
    ),
    (
        "web.yml",
        "lint",
        "eslint",
        [
            "src/{n}/{m}.tsx",
            "  {k}:10  error  '{o}' is defined but never used  @typescript-eslint/no-unused-vars",
        ],
    ),
    (
        "web.yml",
        "unit",
        "jest",
        [
            "FAIL src/{n}/{N}{M}.test.tsx",
            "  {N}{M} > {b} the {a} {o}",
            "    Error: expect(received).toBe(expected) // Object.is equality",
        ],
    ),
    (
        "web.yml",
        "build",
        "npm ci",
        ["npm error code ETARGET", "npm error notarget No matching version found for {n}-{m}@^{k}.0.0."],
    ),
    (
        "web.yml",
        "build",
        "vite build",
        ["error during build:", 'Could not resolve "./{n}/{m}" from "src/{o}/index.ts"'],
    ),
    (
        "e2e.yml",
        "browser",
        "playwright test",
        [
            "  1) [chromium] {n}.spec.ts:{k}:3 {b} the {a} {m}",
            "    Error: expect(locator).toBeVisible() failed",
            "    waiting for locator('#{n}-{m}')",
        ],
    ),
    (
        "go.yml",
        "race",
        "go test",
        [
            "--- FAIL: Test{N}{M} (0.{k}s)",
            "    {n}_test.go:{k}: got {v}, want {w}",
            "FAIL	example.com/shop/{n}	0.{k}s",
        ],
    ),
    (
        "rust.yml",
        "check",
        "cargo check",
        [
            "error[E0425]: cannot find function `{b}_{n}` in this scope",
            "   --> core/src/{m}.rs:{k}:9",
            "error: could not compile `shop-{o}` (lib) due to 1 previous error",
        ],
    ),
    (
        "java.yml",
        "test",
        "gradle test",
        [
            "{N}{M}Test > {b}{A}{O} FAILED",
            "    org.opentest4j.AssertionFailedError: expected: <{v}> but was: <{w}>",
            "{k} tests completed, 1 failed",
        ],
    ),
    (
        "ci.yml",
        "types",
        "mypy",
        ['src/shop/{n}/{m}.py:{k}: error: "{N}" has no attribute "{o}"  [attr-defined]'],
    ),
    (
        "ci.yml",
        "migrations",
        "manage.py migrate",
        ['django.db.utils.ProgrammingError: relation "{n}s_{m}" does not exist'],
    ),
    (
        "infra.yml",
        "validate",
        "terraform validate",
        [
            "Error: Missing required argument",
            '  on modules/{n}/main.tf line {k}, in resource "aws_{m}" "{o}":',
            'The argument "{a}_{m}" is required, but no definition was found.',
        ],
    ),
    (
        "image.yml",
        "image",
        "docker build",
        [
            'ERROR: failed to solve: process "/bin/sh -c ./{b}-{n}.sh" did not complete successfully: exit code: 1'
        ],
    ),
    (
        "ruby.yml",
        "rspec",
        "rspec",
        [
            "Failure/Error: expect({n}.{m}).to eq({v})",
            "rspec ./spec/{n}s/{m}_spec.rb:{k} # {N} {b} the {a} {o}",
        ],
    ),
    (
        "php.yml",
        "phpunit",
        "phpunit",
        ["{k}) Shop\\Tests\\{N}{M}Test::test{A}{O}", "Failed asserting that {v} matches expected {w}."],
    ),
    ("deploy.yml", "preview", "Deploy the preview", ["Error: {n}-{m} exited with status {k}: {a} {o}"]),
    (
        "dotnet.yml",
        "build",
        "dotnet build",
        ["{N}s/{M}.cs({k},17): error CS1061: '{N}' does not contain a definition for '{O}'"],
    ),
]


def letters(count: int, start: float) -> Iterator[dict]:
    pick = random.Random(1)
    made = [
        "".join(pick.choice(string.ascii_lowercase) for _ in range(pick.randint(4, 9))) for _ in range(6000)
    ]
    common = "error failed test expected module type line file not found in the to of".split()
    for index in range(count):
        job = pick.choice(["unit", "build", "lint", "types", "browser", "image"])
        lines = [
            " ".join(pick.choice(common) if pick.random() < 0.4 else pick.choice(made) for _ in range(9))
            for _ in range(3)
        ]
        yield _row(index, start, job, None, "\n".join(f"error: {line}" for line in lines))


def tools(count: int, start: float) -> Iterator[dict]:
    pick = random.Random(2)
    for index in range(count):
        workflow, job, step, core = pick.choice(FAILURES)
        n, m, o = pick.sample(NOUNS, 3)
        a = pick.choice(ADJECTIVES)
        values = {"n": n, "m": m, "o": o, "N": n.title(), "M": m.title(), "O": o.title()}
        values |= {"a": a, "A": a.title(), "b": pick.choice(VERBS)}
        values |= {"v": pick.choice(VALUES), "w": pick.choice(VALUES), "x": pick.choice(ERRORS)}
        values["k"] = pick.randint(2, 400)
        names = (workflow, job, step) if pick.random() < 0.5 else None
        text = [line.format(**values) for line in core]
        yield _row(index, start, job, names, "\n".join([*text, CLOSING]))


def _row(index: int, start: float, job: str, names: tuple | None, text: str) -> dict:
    """A line of the evaluation's format: a run's failure with ``names``, else a lane's."""
    row = {"id": f"f{index}", "role": "record", "family": "unrelated", "source": "run" if names else "lane"}
    row |= {"at": start + index, "pr": 100_000 + index, "text": text, "resolved": start + index + 1}
    row |= {"fix": {"kind": "push", "summary": ""}}
    return row | ({"names": list(names)} if names else {"klass": "own", "checks": [job]})


GROWTH = {"letters": letters, "tools": tools}
