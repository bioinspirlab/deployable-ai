# Generated from tritoncam_expanding_donut.tl by scripts/make_optimcam_missions.py in triton-deployable-ai. Edit the tritoncam file, not this one.
mission expanding_donut {
  """
  Expanding-donut mission for Galene LRAUV (Optim camera).
  """

  arguments {
    MissionTimeout = 3 hour
      """
      Maximum duration of mission
      """

    NeedCommsTime = 1 hour
      """
      How often to surface for communications
      """

    MinSearchDepth = 10 meter
      """Min search depth (also clamps backseat spiral band)."""

    MaxSearchDepth = 60 meter
      """Max search depth (also clamps backseat spiral band)."""

    CircleMinDepth = 10 meter
      """Backseat-owned (_.CircleMinDepth); do not set."""

    CircleMaxDepth = 75 meter
      """Backseat-owned (_.CircleMaxDepth); do not set."""

    Speed = 1 meter_per_second
      """
      Vehicle speed. Updated by backseat via _.speed_command.
      """

    YoYoDownPitch = -15 degree
      """
      Vehicle pitch while diving (negative = nose down).
      """

    YoYoUpPitch = 15 degree
      """
      Vehicle pitch while climbing (positive = nose up).
      """

    RudderAngleDonut = 15 degree
      """Backseat-owned (_.RudderCommand); set BsRudderStart/BsRudderEnd instead."""

    StateUpdateDelay = 1 second
      """
      Minimum time delay between state updates to avoid rapid changes.
      """

    # StandardEnvelopes limits (keep MaxSafeDepth > MaxSearchDepth).
    MinAltitude = 5 meter
    MaxSafeDepth = 100 meter
    MinOffshore = 1.5 kilometer

    Repeat = 100 count
      """
      Number of laps of the waypoint list.
      """

    Lat[1..7] = NaN degree
      """Latitude of waypoint {$} (NaN = skipped; set at least one)."""

    Lon[1..7] = NaN degree
      """Longitude of waypoint {$} (NaN = skipped)."""

    CaptureRadius = 50 meter
      """Waypoint is reached within this distance (> 0). NaN = on crossing the
         line through it perpendicular to the approach, which a leg can cross
         far from the waypoint."""

    MassHold = true
      """
      Set to True to hold mass at default position.
      """

    # --- Backseat config (published as _.bs_*) ---
    PublishPeriod = 2 second
      """Re-publish period for _.bs_* config."""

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

    BsSpiralGrowthMinutes = 10 count
      """Minutes for rudder to decay from BsRudderStart to BsRudderEnd."""

    BsMaxSpiralMinutes = 20 count
      """Forced spiral exit in minutes (0 = exit on low signal only)."""

    BsNumProfilesAvgPeakDepth = 0 count
      """High-signal profiles averaged for spiral center depth (0 = BsThreshHighSignalCounts)."""

    LightMode = 2 count
      """MultiRay mode at depth: 0 = off, 1 = red, 2 = white."""

    LightsOnDepth = 5 meter
      """Lights on deeper than this, except while surfacing for comms."""

    LightsOffDepth = 3 meter
      """Lights off shallower than this. Must be less than LightsOnDepth, or the lights stay off."""
  }

  # --- Mission Start ---
  timeout duration=MissionTimeout

  insert id="NeedComms" Insert/NeedComms.tl
  assign in sequence NeedComms:DiveInterval = NeedCommsTime

  insert Insert/StandardEnvelopes.tl
  assign in sequence StandardEnvelopes:MinAltitude = MinAltitude
  assign in sequence StandardEnvelopes:MaxDepth = MaxSafeDepth
  assign in sequence StandardEnvelopes:MinOffshore = MinOffshore

  # Seed circle band before first backseat publish.
  assign in sequence CircleMinDepth = MinSearchDepth
  assign in sequence CircleMaxDepth = MaxSearchDepth

  # --- Backseat Parameter Updates ---
  aggregate UpdateCircleMin {
    run when (
      elapsed ( customUri "_.CircleMinDepth" ) < ( elapsed ( CircleMinDepth ) )
      and ( elapsed ( CircleMinDepth ) > StateUpdateDelay )
    )
    assign in sequence CircleMinDepth = customUri "_.CircleMinDepth"
    syslog info "Backseat updated CircleMinDepth: " + CircleMinDepth~meter
  }

  aggregate UpdateCircleMax {
    run when (
      elapsed ( customUri "_.CircleMaxDepth" ) < ( elapsed ( CircleMaxDepth ) )
      and ( elapsed ( CircleMaxDepth ) > StateUpdateDelay )
    )
    assign in sequence CircleMaxDepth = customUri "_.CircleMaxDepth"
    syslog info "Backseat updated CircleMaxDepth: " + CircleMaxDepth~meter
  }

  aggregate UpdateSpeed {
    run when (
      elapsed ( customUri "_.speed_command" ) < ( elapsed ( Speed ) )
      and (elapsed ( Speed ) > StateUpdateDelay)
    )
    assign in sequence Speed = customUri "_.speed_command"
  }

  # --- Publish config to backseat (requires BackseatComponent.fullSlateAccess=1) ---
  aggregate PublishBackseatParams {
    run when ( elapsed ( customUri "_.bs_strategy" ) > PublishPeriod )

    # Strategy 3 = expanding_donut
    assign in sequence customUri "_.bs_strategy"                  = 3 count
    assign in sequence customUri "_.bs_min_depth_limit"           = MinSearchDepth
    assign in sequence customUri "_.bs_max_depth_limit"           = MaxSearchDepth
    assign in sequence customUri "_.bs_target_species"            = BsTargetSpecies
    assign in sequence customUri "_.bs_signal_threshold"          = BsSignalThreshold
    assign in sequence customUri "_.bs_thresh_high_signal_counts" = BsThreshHighSignalCounts
    assign in sequence customUri "_.bs_thresh_low_signal_counts"  = BsThreshLowSignalCounts
    assign in sequence customUri "_.bs_median_window_samples"     = BsMedianWindowSamples
    assign in sequence customUri "_.bs_ma_window_seconds"         = BsMaWindowSeconds
    assign in sequence customUri "_.bs_rudder_start"              = BsRudderStart
    assign in sequence customUri "_.bs_rudder_end"                = BsRudderEnd
    assign in sequence customUri "_.bs_spiral_growth_minutes"     = BsSpiralGrowthMinutes
    assign in sequence customUri "_.bs_max_spiral_minutes"        = BsMaxSpiralMinutes
    assign in sequence customUri "_.bs_num_profiles_avg_peak_depth" = BsNumProfilesAvgPeakDepth
  }

  # Backseat decays _.RudderCommand while spiraling.
  aggregate UpdateRudder {
    run when (
      elapsed ( customUri "_.RudderCommand" ) < ( elapsed ( RudderAngleDonut ) )
      and ( elapsed ( RudderAngleDonut ) > StateUpdateDelay )
    )
    assign in sequence RudderAngleDonut = customUri "_.RudderCommand"
  }

  # --- Science & Backseat Payload ---
  insert id="Science" Insert/Science.tl

  insert Insert/BackseatDriver.tl
  assign in sequence BackseatDriver:EnableBackseat = true

  insert Insert/PowerOnly.tl

  # Optim camera: the frontseat keeps the camera on for the whole mission.
  assign in sequence PowerOnly:SampleLoad1 = true

  # MultiRay lights: the frontseat sets the light mode. The Optim backseat cannot.
  assign in sequence Sensor:MultiRay.lightModeCommand = 0 count

  readData strategy="MinError" {
    Sensor:MultiRay.lightModeLog
  }

  aggregate LightsOn {
    run when (
      ( not NeedComms:IsActive )
      and ( Universal:depth > LightsOnDepth )
      and ( LightsOffDepth < LightsOnDepth )
      and ( Sensor:MultiRay.lightModeCommand != LightMode )
    )
    syslog info "MultiRay light mode set to " + LightMode~count
    assign in sequence Sensor:MultiRay.lightModeCommand = LightMode
  }

  aggregate LightsOff {
    run when (
      (
        NeedComms:IsActive
        or ( Universal:depth < LightsOffDepth )
        or isNaN ( Universal:depth )
        or isNaN ( LightsOnDepth )
        or isNaN ( LightsOffDepth )
        or ( LightsOffDepth >= LightsOnDepth )
      )
      and ( Sensor:MultiRay.lightModeCommand != 0 count )
    )
    syslog info "MultiRay lights off"
    assign in sequence Sensor:MultiRay.lightModeCommand = 0 count
  }

  behavior Guidance:BackseatDriver {
    run in parallel
  }

  # --- Check for comms before diving ---
  call id="StartingMission" priorityHere=false refId="NeedComms"

  # --- Vehicle Control ---
  behavior Guidance:Buoyancy {
    run in parallel
    set position = Control:VerticalControl.buoyancyNeutral
  }

  behavior Guidance:Pitch {
    run while ( MassHold )
    set massPosition = Control:VerticalControl.massDefault
  }

  behavior Guidance:SetSpeed {
    run in parallel
    set speed = Speed
  }

  behavior Guidance:AltitudeEnvelope {
    run in parallel
    set minAltitude = MinAltitude
  }

  # isNaN handles startup before backseat's first publish.
  aggregate Search {
    run while (
      isNaN ( customUri "_.InYoyoCircle" )
      or ( customUri "_.InYoyoCircle" < 1 count )
    )

    behavior Guidance:DepthEnvelope {
      run in parallel
      set minDepth = MinSearchDepth
      set maxDepth = MaxSearchDepth
      set downPitch = YoYoDownPitch
      set upPitch = YoYoUpPitch
    }

    behavior Guidance:YoYo {
      run in parallel
      set downPitch = YoYoDownPitch
      set upPitch = YoYoUpPitch
    }
  }

  aggregate CircleBand {
    run while ( customUri "_.InYoyoCircle" >= 1 count )

    aggregate YoyoEnvelope {
      run in sequence

      # Wait for UpdateCircleMin/Max to latch before DepthEnvelope evaluates them.
      behavior Guidance:Wait {
        run in sequence
        set duration = 2 second
      }

      aggregate ActiveBand {
        run in sequence

        behavior Guidance:DepthEnvelope {
          run in parallel
          set minDepth = CircleMinDepth
          set maxDepth = CircleMaxDepth
          set downPitch = YoYoDownPitch
          set upPitch = YoYoUpPitch
        }

        behavior Guidance:YoYo {
          run in parallel
          set downPitch = YoYoDownPitch
          set upPitch = YoYoUpPitch
        }

        # Hold band until CircleBand exits.
        behavior Guidance:Wait {
          run in sequence
          set duration = 10000 hour
        }
      }
    }
  }

  # Declared above Lap so its rudder outranks the active Waypoint.
  aggregate ExpandingDonut {
    run while ( customUri "_.InYoyoCircle" >= 1 count )

    # Re-read RudderAngleDonut each tick as it decays.
    behavior Guidance:Point {
      run in parallel
      set forceUpdate = true
      set rudderAngle = RudderAngleDonut
    }
  }

  # --- Example test triangle (uncomment to hardcode) ---
  # assign in sequence Lat[1] = 36.812 degree
  # assign in sequence Lon[1] = -121.808 degree
  # assign in sequence Lat[2] = 36.807 degree
  # assign in sequence Lon[2] = -121.814 degree
  # assign in sequence Lat[3] = 36.802 degree
  # assign in sequence Lon[3] = -121.808 degree

  aggregate Lap {
    run in sequence repeat = Repeat

    macro $k = 1..7 {
      aggregate Wpt$k {
        run in sequence

        break if ( isNaN ( Lat[$k] ) or ( isNaN ( Lon[$k] ) ) )

        behavior Guidance:Waypoint {
          run in sequence
          set latitude = Lat[$k]
          set longitude = Lon[$k]
          set captureRadius = CaptureRadius
        }
      }
    }
  }
}
