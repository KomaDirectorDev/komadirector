# Storyboard sample (FR-5)

Synthetic storyboard sample used by `tests/test_storyboard_import.py`: a storyboard JSON file, the
in-between plan that belongs to it, and the panel images both refer to. It was generated from three
synthetic pages drawn by a script (numbered panels with rays; no third-party material). The prompts
of the plan come from a template, not from a model.

- `work/sample/storyboard.json`: `jobId`, `fps`, `width`, `height` and `panels` (each with `id`, its image `src`,
  `durationFrames`, `motion`, `focus`, `shake`, `transition` and `polygon`).
- `work/sample/inbetween_plan.json`: `boundaries` between consecutive panels, with a prompt each.
- `renderer/public/`: the folder the `src` paths (`work/sample/crops/...`) are relative to.

The two JSON files are unchanged. The 12 crops are stored as 8-bit grayscale PNGs to keep the
repository small.
