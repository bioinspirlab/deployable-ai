# Generated from tritoncam_circle_hotspot.tl by scripts/make_optimcam_missions.py in triton-deployable-ai. Edit the tritoncam file, not this one.
mission circle_hotspot {
  """
  Circle-Hotspot mission for Galene LRAUV (Optim camera) 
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
      """Min search depth (also clamps backseat circle band)."""

    MaxSearchDepth = 60 meter
      """Max search depth (also clamps backseat circle band)."""

    CircleMinDepth = 10 meter
      """Backseat-owned (_.CircleMinDepth); do not set."""

    CircleMaxDepth = 60 meter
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

    RudderAngleYoyoCircle = 5 degree
      """
      Rudder angle applied while circling a hotspot.
      """

    StateUpdateDelay = 1 second
      """
      Minimum time delay between state updates to avoid rapid changes.
      """

    # StandardEnvelopes limits (keep MaxSafeDepth > MaxSearchDepth).
    MinAltitude = 5 meter
    MaxSafeDepth = 100 meter
    MinOffshore = 1.5 kilometer

    Repeat = 100 count
      """Max Lap iterations (consumed per lap and per circle interruption)."""

    Lat[1..7] = NaN degree
      """Latitude of waypoint {$} (NaN = skipped; set at least one)."""

    Lon[1..7] = NaN degree
      """Longitude of waypoint {$} (NaN = skipped)."""

    WaypointReached[1..7] = false
      """Internal state (do not set): tracks completed waypoints to resume after a circle."""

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
      """Consecutive high profiles to enter circle."""

    BsThreshLowSignalCounts = 1 count
      """Consecutive low profiles to exit circle."""

    BsMedianWindowSamples = 5 count
      """Median-filter length (samples)."""

    BsMaWindowSeconds = 8 second
      """Moving-average window."""

    BsMaxCircleMinutes = 20 count
      """Forced circle exit in minutes (0 = exit on low signal only)."""

    BsNumProfilesAvgPeakDepth = 0 count
      """High-signal profiles averaged for circle center depth (0 = BsThreshHighSignalCounts)."""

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

    # Strategy 1 = circle_hotspot
    assign in sequence customUri "_.bs_strategy"                  = 1 count
    assign in sequence customUri "_.bs_min_depth_limit"           = MinSearchDepth
    assign in sequence customUri "_.bs_max_depth_limit"           = MaxSearchDepth
    assign in sequence customUri "_.bs_target_species"            = BsTargetSpecies
    assign in sequence customUri "_.bs_signal_threshold"          = BsSignalThreshold
    assign in sequence customUri "_.bs_thresh_high_signal_counts" = BsThreshHighSignalCounts
    assign in sequence customUri "_.bs_thresh_low_signal_counts"  = BsThreshLowSignalCounts
    assign in sequence customUri "_.bs_median_window_samples"     = BsMedianWindowSamples
    assign in sequence customUri "_.bs_ma_window_seconds"         = BsMaWindowSeconds
    assign in sequence customUri "_.bs_max_circle_minutes"        = BsMaxCircleMinutes
    assign in sequence customUri "_.bs_num_profiles_avg_peak_depth" = BsNumProfilesAvgPeakDepth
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

  # --- Example test triangle (uncomment to hardcode) ---
  # assign in sequence Lat[1] = 36.812 degree
  # assign in sequence Lon[1] = -121.808 degree
  # assign in sequence Lat[2] = 36.807 degree
  # assign in sequence Lon[2] = -121.814 degree
  # assign in sequence Lat[3] = 36.802 degree
  # assign in sequence Lon[3] = -121.808 degree

  # Resumable waypoint list: WaypointReached flags let transit resume after a circle.
  aggregate Lap {
    run in sequence repeat = Repeat

    # Reopen list when all waypoints are done (clearing [1] cascades the rest).
    aggregate StartNextLap {
      run when (
        WaypointReached[1]
        and WaypointReached[2]
        and WaypointReached[3]
        and WaypointReached[4]
        and WaypointReached[5]
        and WaypointReached[6]
        and WaypointReached[7]
      )

      assign in sequence WaypointReached[1] = false
    }

    aggregate Wpt1 {
      run in sequence

      break if (
        WaypointReached[1]
        or ( customUri "_.InYoyoCircle" >= 1 count )
      )

      # Skip NaN waypoints while still marking them reached.
      aggregate Transit1 {
        run in sequence

        break if ( isNaN ( Lat[1] ) or ( isNaN ( Lon[1] ) ) )

        behavior Guidance:Waypoint {
          run in sequence
          set latitude = Lat[1]
          set longitude = Lon[1]
        }
      }

      assign in sequence WaypointReached[2] = false
      assign in sequence WaypointReached[1] = true
    }

    macro $k = 2..6 {
      aggregate Wpt$k {
        run in sequence

        break if (
          WaypointReached[$k]
          or ( not ( WaypointReached[$k - 1] ) )
          or ( customUri "_.InYoyoCircle" >= 1 count )
        )

        aggregate Transit$k {
          run in sequence

          break if ( isNaN ( Lat[$k] ) or ( isNaN ( Lon[$k] ) ) )

          behavior Guidance:Waypoint {
            run in sequence
            set latitude = Lat[$k]
            set longitude = Lon[$k]
          }
        }

        assign in sequence WaypointReached[$k + 1] = false
        assign in sequence WaypointReached[$k] = true
      }
    }

    aggregate Wpt7 {
      run in sequence

      break if (
        WaypointReached[7]
        or ( not ( WaypointReached[6] ) )
        or ( customUri "_.InYoyoCircle" >= 1 count )
      )

      aggregate Transit7 {
        run in sequence

        break if ( isNaN ( Lat[7] ) or ( isNaN ( Lon[7] ) ) )

        behavior Guidance:Waypoint {
          run in sequence
          set latitude = Lat[7]
          set longitude = Lon[7]
        }
      }

      assign in sequence WaypointReached[7] = true
    }

    aggregate YoyoCircleHotspot {
      # Hold circle rudder until _.InYoyoCircle clears.
      run in sequence
      break if ( customUri "_.InYoyoCircle" < 1 count )

      behavior Guidance:Point {
        run in parallel
        set rudderAngle = RudderAngleYoyoCircle
      }

      behavior Guidance:Wait {
        run in sequence
        set duration = MissionTimeout
      }
    }
  }
}
