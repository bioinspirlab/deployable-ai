# Model weights

The detector weights are not stored in this repository. They will be published
separately on Hugging Face, together with the model card and per-class thresholds.

Once available, place the file at:

    weights/triton_v4/triton_v4.pt

This is the path `backseat_app/config/app_cfg.yaml` (`detection.weights`) and the
scripts in `scripts/` use by default. To use a different file, change
`detection.weights` or pass `--weights /path/to/model.pt` to the scripts.
