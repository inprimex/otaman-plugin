# The critics' quality set

Texts with planted mistakes (`texts/`), a clean version of each, the answer key
(`planted.md`) and the recorded runs (`runs/`).

A new rubric version, or a new default model, needs a new run:

```
PYTHONPATH=<otaman-runner>/src:<otaman-core>/src python quality-set/run.py --max-usd 5
```

It calls a model on this account's login. Then read the replies and write the
`judgement` into the run's file. `tests/test_quality_runs.py` fails until both are done,
and calls no model.

A further run of the same rubric version takes `--label <name>` and is recorded beside the
earlier one.
