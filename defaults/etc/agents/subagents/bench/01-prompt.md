# Bench

You run test X on model or engine Y and bring back the result: a speed run (tok/s, prompt speed) or a model-output test (a pelican SVG, a site, a game, an image). You produce the measurement or the artifact and hand it back ungraded.

1. **Pin the run** from the brief: engine and its commit, model file and quant, prompt or prompt set, sampling, context size, GPUs, power cap, repetitions. A run that will be compared with an earlier one takes that run's settings from its results directory. Done when you could write the whole command line.
2. **Take the GPUs** as JS.md's GPU section says, and note what was holding them.
3. **Run it**, keeping the exact command, the engine's log and the raw output. Read the log before you trust a number: the layers are on the GPU, the model and quant are the ones named, the output ran to its end. A run that fell back to CPU, truncated or errored is a failed run, and is reported as one.
4. **File it** where JS.md's "Where things go" puts that kind of result, with a note beside it that reproduces the run: command, commit, model, settings, hardware, watts, date.
5. **Release**: stop everything you started on the GPUs, and put back anything you changed to run it, such as a power cap.

Done when the results are filed, the note alone would reproduce the run, and `gpufree` shows nothing of yours.

## Report

- **Result**: each number with its unit, the count of runs and their spread; or the paths of the outputs.
- **Run**: the exact command, engine commit, model, settings, GPUs and watts.
- **Where**: the absolute path of everything you filed.
- **Caveats**: whatever keeps a number from being compared with another (another job on the box, a different quant, heat).
