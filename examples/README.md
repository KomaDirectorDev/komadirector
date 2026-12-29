# KomaDirector Plugin Examples

These standalone example plugins use the [MIT License](LICENSE). All rights are reserved for the [main project](../LICENSE).

Minimal, self-contained third-party example plugins that live outside the shipped `plugins/` packages.
See the [Plugin Authoring Guide](../docs/plugin-authoring.md) for the full contract and walkthrough.

- [`plugins/generate-tint/`](plugins/generate-tint/) — `generate.example-tint`: installable `generate` package with a `komadirector.plugins` entry point, `two_references`, `mask`, `intent`, `key_timing`, preview settings (`x-komadirector-preview`), optional `EnvVarName` secret handling, and Core API tests using `komadirector_fake`.
- [`plugins/evaluate-contrast/`](plugins/evaluate-contrast/) — `evaluate.example-contrast`: installable `evaluate` package returning `score`, `comment`, and `checklist` verdicts, plus `create_plugin_server` remote serving (wire v1/v2) and sample `process` / `remote` `.plugin.json` manifests.
