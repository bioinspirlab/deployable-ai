# Generated from tritoncam_adaptive_yoyo.tl by scripts/make_optimcam_missions.py in triton-deployable-ai. Edit the tritoncam file, not this one.
mission adaptive_yoyo {
  """
  Adaptive YoYo mission for Galene LRAUV (Optim camera).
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
      """Min search depth (DepthEnvelope and _.bs_min_depth_limit)."""

    MaxSearchDepth = 60 meter
      """Max search depth (DepthEnvelope and _.bs_max_depth_limit)."""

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

    StateUpdateDelay = 1 second
      """
      Minimum time delay between state updates to avoid rapid changes.
      """

    MinAltitude = 5 meter
    MaxSafeDepth = 100 meter
    MinOffshore = 1.5 kilometer

    Repeat = 10 count
      """
      Number of times to cycle through the waypoint list.
      """

    Lat[1..7] = NaN degree
      """Latitude of waypoint {$} (NaN = skipped; set at least one)."""

    Lon[1..7] = NaN degree
      """Longitude of waypoint {$} (NaN = skipped)."""

    MassHold = true
      """
      Set to True to hold mass at default position.
      """

    BuoyancyHold = true
      """
      Set to True to hold buoyancy at neutral position.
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

    BsMinPeakThreshold = 1 count
      """Peak noise floor before adaptive flip engages."""

    BsPeakFraction = 0.5 count
      """Flip when smoothed signal drops below this fraction of tracked peak."""

    BsMedianWindowSamples = 1 count
      """Median-filter length (samples)."""

    BsMaWindowSeconds = 2 second
      """Moving-average window."""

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

  # --- Backseat Parameter Updates ---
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

  # --- Science & Backseat Payload ---
  # Logging only; backseat owns the adaptive flip via _.GoDown.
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

  # Top-level yoyo pitch + altitude limits
  behavior Guidance:DepthEnvelope {
    run in parallel
    set downPitch = YoYoDownPitch
    set upPitch = YoYoUpPitch
  }

  behavior Guidance:AltitudeEnvelope {
    run in parallel
    set minAltitude = MinAltitude
  }

  # --- Example test triangle (uncomment to hardcode) ---
  # assign in sequence Lat[1] = 36.812 degree
  # assign in sequence Lon[1] = -121.808 degree
  # assign in sequence Lat[2] = 36.807 degree
  # assign in sequence Lon[2] = -121.814 degree
  # assign in sequence Lat[3] = 36.802 degree
  # assign in sequence Lon[3] = -121.808 degree

  # --- YoYo while transiting waypoints ---
  aggregate Lap {
    run in sequence repeat = Repeat

    macro $i = 1..7 {
      aggregate Wpt$i {
        run in sequence

        behavior Guidance:DepthEnvelope {
          run in parallel
          set minDepth = MinSearchDepth
          set maxDepth = MaxSearchDepth
        }

        behavior Guidance:Pitch {
          run while ( customUri "_.GoDown" >= 1 count )
          set pitch = YoYoDownPitch
        }

        behavior Guidance:Pitch {
          run while ( customUri "_.GoDown" < 1 count )
          set pitch = YoYoUpPitch
        }

        behavior Guidance:Waypoint {
          run in sequence
          set latitude = Lat[$i]
          set longitude = Lon[$i]
        }
      }
    }
  }
}
