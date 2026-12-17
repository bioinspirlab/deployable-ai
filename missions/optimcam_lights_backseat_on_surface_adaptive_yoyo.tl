#   Copyright (c) 2024 MBARI
#   MBARI Proprietary Information. Confidential. All Rights Reserved
#   Unauthorized copying or distribution of this file via any medium is strictly
#   prohibited.
#
#   WARNING - This file contains information whose export is restricted by the
#   Export Administration Act of 1979 (Title 50, U.S.C., App. 2401 et seq.), as
#   amended. Violations of these export laws are subject to severe civil and/or
#   criminal penalties.

# SURFACE BENCH TEST for the adaptive backseat (strategy 0 = adaptive_yoyo).

# Generated from tritoncam_run_backseat_on_surface_adaptive_yoyo.tl by scripts/make_optimcam_missions.py in triton-deployable-ai. Edit the tritoncam file, not this one.
mission lights_backseat_on_surface_adaptive_yoyo {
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

    BsMinPeakThreshold = 1 count
      """Peak noise floor before adaptive flip engages."""

    BsPeakFraction = 0.5 count
      """Flip when smoothed signal drops below this fraction of tracked peak."""

    BsMedianWindowSamples = 1 count
      """Median-filter length (samples)."""

    BsMaWindowSeconds = 2 second
      """Moving-average window."""

    LightMode = 2 count
      """MultiRay mode for the lights test: 0 = off, 1 = red, 2 = white."""

    LightsStartDelay = 30 second
      """Wait this long after the mission starts before the lights go on."""

    LightsOnDuration = 1 minute
      """Lights stay on this long, then go off. Keep it short out of the water."""
  }

  # Power the science payload.

  insert id="Science" Insert/Science.tl

  # Power the Backseat payload.

  insert Insert/BackseatDriver.tl

  assign in sequence BackseatDriver:EnableBackseat = true

  insert Insert/PowerOnly.tl

  # Optim camera: the frontseat keeps the camera on for the whole mission.
  assign in sequence PowerOnly:SampleLoad1 = true

  # MultiRay lights test: on after LightsStartDelay for LightsOnDuration, then off.
  assign in sequence Sensor:MultiRay.lightModeCommand = 0 count

  readData strategy="MinError" {
    Sensor:MultiRay.lightModeLog
  }

  # Parallel to the rest of the mission; the steps inside run in sequence.
  aggregate LightsTest {
    run in parallel

    aggregate Steps {
      run in sequence

      behavior Guidance:Wait {
        run in sequence
        set duration = LightsStartDelay
      }

      syslog important "MultiRay lights test: mode " + LightMode~count
           + " for " + LightsOnDuration~minute
      assign in sequence Sensor:MultiRay.lightModeCommand = LightMode

      behavior Guidance:Wait {
        run in sequence
        set duration = LightsOnDuration
      }

      assign in sequence Sensor:MultiRay.lightModeCommand = 0 count
      syslog important "MultiRay lights test done, lights off"

      # Hold here so the test runs once. A finished parallel aggregate starts again.
      behavior Guidance:Wait {
        run in sequence
        set duration = 9999 hour
      }
    }
  }

  # Run the backseat guidance so it processes on-surface.

  behavior Guidance:BackseatDriver {
    run in parallel
  }

  # --- Publish config to backseat (requires BackseatComponent.fullSlateAccess=1) ---
  aggregate PublishBackseatParams {
    run when ( elapsed ( customUri "_.bs_strategy" ) > PublishPeriod )

    # Strategy 0 = adaptive_yoyo
    assign in sequence customUri "_.bs_strategy"              = 0 count
    assign in sequence customUri "_.bs_min_depth_limit"       = MinSearchDepth
    assign in sequence customUri "_.bs_max_depth_limit"       = MaxSearchDepth
    assign in sequence customUri "_.bs_target_species"          = BsTargetSpecies
    assign in sequence customUri "_.bs_min_peak_threshold"    = BsMinPeakThreshold
    assign in sequence customUri "_.bs_peak_fraction"         = BsPeakFraction
    assign in sequence customUri "_.bs_median_window_samples" = BsMedianWindowSamples
    assign in sequence customUri "_.bs_ma_window_seconds"     = BsMaWindowSeconds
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
      # Bench mission: no drop weight burn. Log the timeout and go on.
      timeout duration=P2H {
        syslog important "No Iridium comms for 2 h. Bench mission: no drop weight burn."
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

  syslog important "Restarting logs and lights_backseat_on_surface_adaptive_yoyo mission."

  behavior Guidance:Execute {
    run in sequence

    set command = "restart logs"
  }
}
