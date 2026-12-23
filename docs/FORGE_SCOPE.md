# Forge integration scope

## Decision

NyxExtended does not copy the full upstream Forge research tree into the shipping desktop agent.

Upstream Forge is a separate research/training workflow, not a ready-to-call Nyx runtime module. Its `fast_ground.py` inference path constructs a `Grounder` from a local Holo 3.1-4B snapshot (`results/holo_processor`), locally trained spatial/attention weights (`results/nyx_attention/attention.pt`), a calibrated `policy.json`, and the verified Stage 2 model/probe mirror. It uses PyTorch, Transformers and a CUDA GPU. These assets are not part of the ordinary Nyx installer and are not reproducible from the desktop install alone.

The Forge API returns a proposed image-local point and a route label (`direct`, `generation`, or `abstain`). It deliberately does not move the pointer or click. Its own README warns that confidence is not a calibrated probability that a click is safe. A Nyx integration would therefore still need to pass every proposal through the existing window fences, accessibility checks, fresh-frame verification and action authorization.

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
