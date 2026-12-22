# Forge integration scope

## Decision

NyxExtended does not copy the full upstream Forge research tree into the shipping desktop agent.

Upstream Forge is a separate research/training workflow. Its README and phase notes describe local Holo snapshots, separately prepared datasets, trained checkpoints, and GPU-oriented Python tooling. Those artifacts are not part of the ordinary Nyx runtime and are not reproducible from the desktop installer alone.

The research material also references external datasets and model artifacts whose redistribution terms are not consistently clear from the repository documentation. For that reason, this fork does not redistribute checkpoints, datasets, or training outputs.

## What is carried into the runtime

Instead of importing an unverified training pipeline, NyxExtended carries runtime-safe improvements directly in the screen/action loop:

- A successful click batch cannot be blindly replayed as the exact same click batch; the agent must inspect the new screen and adapt.
- Repeating keyboard patterns remains possible for game controls, with a stricter no-change and repeated-action ceiling.
- Repeat mode runs a new task process only after the previous task process exits with a successful done result.

These safeguards are ordinary runtime code and do not require a separate model download, GPU checkpoint, or dataset.

## Upstream references

- [Kryzern/Nyx Forge directory](https://github.com/Kryzern/Nyx/tree/main/forge)
- [Upstream Forge README](https://github.com/Kryzern/Nyx/blob/main/forge/README.md)

A literal Forge port can be reconsidered once its runtime API, required model artifacts, and dataset redistribution permissions are clearly specified. This document intentionally does not claim that the Forge training stack has been ported.
