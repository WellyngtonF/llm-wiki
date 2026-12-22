# The nightly runs at standard priority and steps back

The two maintenance LaunchAgents ran as `ProcessType: Background`. launchd caps the disk and the cores of such a job. On 2026-12-22 the same work took 8 to 11 times longer that way than without it. The pass does not cost less: it holds its memory and its locks for all that time, and may still be running when the person comes back.

## Decision

- **Both jobs run as `ProcessType: Standard` with `Nice: 10`** (`install_control._launchd_job`). Any program at normal priority gets the processor first, and the pass takes what is left.

## Consequences

- The machine works harder for minutes instead of a little for hours.
- `Nice` orders the processor, not the disk. A pass can be felt by a program that reads a lot at the same moment.
- An update of the code does not change a LaunchAgent. The next run of the installer does.
- Windows and Linux are unchanged: their schedulers never capped the pass.

## Considered Options

- `ProcessType: Adaptive`: meant for jobs that are asked over XPC, which these are not.
- `Standard` without `Nice`: the pass would compete with the person as an equal.
