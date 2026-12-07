# unicon/classic@v6

One run of an entrant's program on one input. Its request compiles and
runs the entrant's code with `unicon/exec` under the task's limits, given
the run's `input` as its data, which it reads at `/data/input`, and
compiles and runs `diff/diff.py` with exec, given
`diff/program.yaml` as its manifest and the program's outbox, as `output`,
and the run's `answer` as its data, under `/data`. A task runs it once per entry of its `runs`, each naming its files.
Each step compiles its source once, before any run, from the machine's
cache when it can; the save checks that `diff/` compiles.

The entrant gives a folder of code and its language, one of `c`, `cpp`,
`java`, `kotlin`, `python`, `javascript`, `typescript`, `csharp`, `rust`,
`r` and `ruby`; the task may narrow the languages. The task gives
`time_limit`, in seconds, and `memory_limit`, in megabytes, and each run's
`input` and `answer`.

Code that does not compile ends every run `compile_error`. A program that
goes over a limit or crashes ends its run there, with no verdict and no
score. Otherwise the diff script writes its `verdict`: `accepted` when
the words the program printed are the answer's, split on spaces, tabs,
carriage returns and line feeds, as testlib's `wcmp` reads them, and
`wrong_answer` when they are not.

The diff script runs with a time limit of 3 s and 256 MB of memory, its
own and not the task's, enough to read two files of output. The planner
counts each step's worst case against a pipeline's 25 minutes, and
exec's is twice its time limit and 3 s more, so each run's compare
counts 9 s beside the solution's, and each step 40 s more, once, for its
compile.

Each run reports `verdict`; `score`, 1 when accepted and 0 when not, and
missing, so its worst, 0, when the program did not finish; `time_ms`, "Run
time" in ms, the program's CPU time; and `memory_kb`, "Memory used" in KB,
its peak memory. The compiler's output is `log`, "Compile log", the same
for every run, so code that does not compile says why.
