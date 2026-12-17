#   Copyright (c) 2024 MBARI
#   MBARI Proprietary Information. Confidential. All Rights Reserved
#   Unauthorized copying or distribution of this file via any medium is strictly
#   prohibited.
#
#   WARNING - This file contains information whose export is restricted by the
#   Export Administration Act of 1979 (Title 50, U.S.C., App. 2401 et seq.), as
#   amended. Violations of these export laws are subject to severe civil and/or
#   criminal penalties.

# SURFACE BENCH TEST for the adaptive backseat (strategy 3 = expanding_donut)

# Generated from tritoncam_run_backseat_on_surface_expanding_donut.tl by scripts/make_optimcam_missions.py in triton-deployable-ai. Edit the tritoncam file, not this one.
mission run_backseat_on_surface_expanding_donut {
  arguments {
    ElapsedSinceMissionStarted = 0 minute

    # --- Backseat config (published as _.bs_*) ---
    PublishPeriod = 2 second
      """Re-publish period for _.bs_* config."""

    MinSearchDepth = 10 meter
      """Published as _.bs_min_depth_limit (unused on surface)."""

    MaxSearchDepth = 60 meter
      """Published as _.bs_max_depth_limit (unused on surface)."""

    BsTargetSpecies = 0 count
      """Target species bitmask (SPECIES_IDS in processing.py). Add the bits:
         Batho filters (inner + outer)=1, Praya dubia=2, all prayiids
         (Praya dubia + Prayiid)=4, Nanomia=8, Physonectae=16, Calycophoran=32,
         krill=64, Medusae=128, ctenophores=256, Oikopleura=512, Salp=1024,
         Chaetognatha=2048, Pteropoda=4096, fish=8192, shrimp=16384.
         0 = use the backseat YAML list."""

    BsSignalThreshold = 10 count
      """Per-profile peak to mark high signal."""

    BsThreshHighSignalCounts = 1 count
      """Consecutive high profiles to start spiral."""

    BsThreshLowSignalCounts = 1 count
      """Consecutive low profiles to exit spiral."""

    BsMedianWindowSamples = 1 count
      """Median-filter length (samples)."""

    BsMaWindowSeconds = 2 second
      """Moving-average window."""

    BsRudderStart = 15 degree
      """Initial (tightest) spiral rudder angle."""

    BsRudderEnd = 3 degree
      """Final (widest) spiral rudder angle."""
  }

  # Power the science payload.

  insert id="Science" Insert/Science.tl

  # Power the Backseat payload.

  insert Insert/BackseatDriver.tl

  assign in sequence BackseatDriver:EnableBackseat = true

  insert Insert/PowerOnly.tl

  # Optim camera: the frontseat keeps the camera on for the whole mission.
  assign in sequence PowerOnly:SampleLoad1 = true

  # Run the backseat guidance so it processes on-surface.

  behavior Guidance:BackseatDriver {
    run in parallel
  }

  # --- Publish config to backseat (requires BackseatComponent.fullSlateAccess=1) ---
  aggregate PublishBackseatParams {
    run when ( elapsed ( customUri "_.bs_strategy" ) > PublishPeriod )

    # Strategy 3 = expanding_donut
    assign in sequence customUri "_.bs_strategy"                  = 3 count
    assign in sequence customUri "_.bs_min_depth_limit"           = MinSearchDepth
    assign in sequence customUri "_.bs_max_depth_limit"           = MaxSearchDepth
    assign in sequence customUri "_.bs_target_species"              = BsTargetSpecies
    assign in sequence customUri "_.bs_signal_threshold"          = BsSignalThreshold
    assign in sequence customUri "_.bs_thresh_high_signal_counts" = BsThreshHighSignalCounts
    assign in sequence customUri "_.bs_thresh_low_signal_counts"  = BsThreshLowSignalCounts
    assign in sequence customUri "_.bs_median_window_samples"     = BsMedianWindowSamples
    assign in sequence customUri "_.bs_ma_window_seconds"         = BsMaWindowSeconds
    assign in sequence customUri "_.bs_rudder_start"              = BsRudderStart
    assign in sequence customUri "_.bs_rudder_end"                = BsRudderEnd
  }

  behavior Guidance:GoToSurface {
    run in progression
  }

  aggregate CheckIn {
    run in sequence repeat=288

    readDatum id="Read_GPS" {
      timeout duration=P5M

      Universal:time_fix
    }

    readDatum id="Read_Iridium" {
      timeout duration=P2H {
        behavior Guidance:Execute {
          run in sequence

          set command = "Burn on"
        }

        syslog critical "Dropped weight due to communications timeout."
      }

      Universal:platform_communications
    }

    behavior Guidance:Wait {
      run in sequence

      set duration = 5 minute
    }

    assign in sequence ElapsedSinceMissionStarted = elapsed ( Universal:mission_started )

    syslog important "run_backseat_on_surface mission has been running for "
         + ElapsedSinceMissionStarted~minute
  }

  syslog important "Restarting logs and run_backseat_on_surface_expanding_donut mission."

  behavior Guidance:Execute {
    run in sequence

    set command = "restart logs"
  }
}
