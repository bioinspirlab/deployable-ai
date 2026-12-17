#   Copyright (c) 2024 MBARI
#   MBARI Proprietary Information. Confidential. All Rights Reserved
#   Unauthorized copying or distribution of this file via any medium is strictly
#   prohibited.
#
#   WARNING - This file contains information whose export is restricted by the
#   Export Administration Act of 1979 (Title 50, U.S.C., App. 2401 et seq.), as
#   amended. Violations of these export laws are subject to severe civil and/or
#   criminal penalties.

# SURFACE BENCH TEST for the adaptive backseat (strategy 2 = hockey_stop)

# Generated from tritoncam_run_backseat_on_surface_hockey_stop.tl by scripts/make_optimcam_missions.py in triton-deployable-ai. Edit the tritoncam file, not this one.
mission run_backseat_on_surface_hockey_stop {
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

    BsDetectionThreshold = 1 count
      """Target counts within BsDetectionMaxGapSec needed to trigger a stop."""

    BsDetectionMaxGapSec = 30 second
      """Trailing detection window length."""

    BsPostDetectionPattern = 3 count
      """Post-detection pattern: 0=straight, 1=circle, 2=spiral, 3=stop."""

    BsLegTimeoutNoDetectionSec = 30 second
      """Exit leg after this duration with no detection."""

    BsSpiralGrowthMinutes = 5 count
      """Spiral rudder decay window (minutes)."""

    BsMaxLegMinutes = 0 count
      """Hard cap on leg duration in minutes (0 = no cap)."""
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

    # Strategy 2 = hockey_stop
    assign in sequence customUri "_.bs_strategy"                     = 2 count
    assign in sequence customUri "_.bs_min_depth_limit"              = MinSearchDepth
    assign in sequence customUri "_.bs_max_depth_limit"              = MaxSearchDepth
    assign in sequence customUri "_.bs_target_species"                 = BsTargetSpecies
    assign in sequence customUri "_.bs_detection_threshold"          = BsDetectionThreshold
    assign in sequence customUri "_.bs_detection_max_gap_sec"        = BsDetectionMaxGapSec
    assign in sequence customUri "_.bs_post_detection_pattern"       = BsPostDetectionPattern
    assign in sequence customUri "_.bs_leg_timeout_no_detection_sec" = BsLegTimeoutNoDetectionSec
    assign in sequence customUri "_.bs_spiral_growth_minutes"        = BsSpiralGrowthMinutes
    assign in sequence customUri "_.bs_max_leg_minutes"              = BsMaxLegMinutes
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

  syslog important "Restarting logs and run_backseat_on_surface_hockey_stop mission."

  behavior Guidance:Execute {
    run in sequence

    set command = "restart logs"
  }
}
