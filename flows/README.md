# Per-Project Journey Configs

Each project owns its own TestBench journey configuration inside its repository at:

```
<ProjectRoot>/.testbench/journeys.yaml
```

You can also split journeys across multiple `.yaml` files inside `<ProjectRoot>/.testbench/` (for example `onboarding.yaml`, `pairing.yaml`, `core.yaml`). TestBench automatically discovers and loads all `*.yaml` files from each project's `.testbench/` directory first, falling back to `TestBench/flows/<project_id>/*.yaml` only when a repository has no `.testbench/` files yet.
