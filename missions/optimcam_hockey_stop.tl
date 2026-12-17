# Generated from tritoncam_hockey_stop.tl by scripts/make_optimcam_missions.py in triton-deployable-ai. Edit the tritoncam file, not this one.
mission hockey_stop {
  """
  Hockey-stop mission for Galene LRAUV (Optim camera).
  Holds TransectDepth while searching; on detection (_.InLeg >= 1), follows
  backseat _.LegDepth and _.RudderCommand. Speed always follows _.speed_command.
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
      """Min search depth (clamps backseat LegDepth; keep TransectDepth inside)."""

    MaxSearchDepth = 60 meter
      """Max search depth (clamps backseat LegDepth; keep TransectDepth inside)."""

    TransectDepth = 50 meter
      """Depth held while searching (_.InLeg < 1)."""

    Speed = 1 meter_per_second
      """Vehicle speed, updated via _.speed_command (negative during stop)."""

    YoYoDownPitch = -15 degree
      """
      Pitch while diving back into the search band (negative = nose down).
      """

    YoYoUpPitch = 15 degree
      """
      Pitch while climbing back into the search band (positive = nose up).
      """

    LegRudder = 15 degree
      """Backseat-owned (_.RudderCommand); set BsLegRudderAngle instead."""

    LegDepth = 50 meter
      """Backseat-owned (_.LegDepth): detection depth held during the leg."""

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

    BsDetectionThreshold = 1 count
      """Target counts within BsDetectionMaxGapSec needed to trigger a stop."""

    BsDetectionMaxGapSec = 30 second
      """Trailing detection window length."""

    BsLegRudderAngle = 15 degree
      """Leg rudder angle (and initial ring for spiral pattern)."""

    BsPostDetectionPattern = 3 count
      """Post-detection pattern: 0=straight, 1=circle, 2=spiral, 3=stop."""

    BsLegTimeoutNoDetectionSec = 30 second
      """Exit leg after this duration with no detection."""

    BsSpiralGrowthMinutes = 5 count
      """Spiral rudder decay window (minutes)."""

    BsMaxLegMinutes = 0 count
      """Hard cap on leg duration in minutes (0 = no cap)."""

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
  aggregate UpdateLegDepth {
    run when (
      elapsed ( customUri "_.LegDepth" ) < ( elapsed ( LegDepth ) )
      and ( elapsed ( LegDepth ) > StateUpdateDelay )
    )
    assign in sequence LegDepth = customUri "_.LegDepth"
  }

  aggregate UpdateSpeed {
    run when (
      elapsed ( customUri "_.speed_command" ) < ( elapsed ( Speed ) )
      and (elapsed ( Speed ) > StateUpdateDelay)
    )
    assign in sequence Speed = customUri "_.speed_command"
  }

  # Track _.RudderCommand (only applied while Leg is active).
  aggregate UpdateRudder {
    run when (
      elapsed ( customUri "_.RudderCommand" ) < ( elapsed ( LegRudder ) )
      and ( elapsed ( LegRudder ) > StateUpdateDelay )
    )
    assign in sequence LegRudder = customUri "_.RudderCommand"
  }

  # --- Publish config to backseat (requires BackseatComponent.fullSlateAccess=1) ---
  aggregate PublishBackseatParams {
    run when ( elapsed ( customUri "_.bs_strategy" ) > PublishPeriod )

    # Strategy 2 = hockey_stop
    assign in sequence customUri "_.bs_strategy"                     = 2 count
    assign in sequence customUri "_.bs_min_depth_limit"              = MinSearchDepth
    assign in sequence customUri "_.bs_max_depth_limit"              = MaxSearchDepth
    assign in sequence customUri "_.bs_target_species"               = BsTargetSpecies
    assign in sequence customUri "_.bs_leg_rudder_angle"             = BsLegRudderAngle
    assign in sequence customUri "_.bs_detection_threshold"          = BsDetectionThreshold
    assign in sequence customUri "_.bs_detection_max_gap_sec"        = BsDetectionMaxGapSec
    assign in sequence customUri "_.bs_post_detection_pattern"       = BsPostDetectionPattern
    assign in sequence customUri "_.bs_leg_timeout_no_detection_sec" = BsLegTimeoutNoDetectionSec
    assign in sequence customUri "_.bs_spiral_growth_minutes"        = BsSpiralGrowthMinutes
    assign in sequence customUri "_.bs_max_leg_minutes"              = BsMaxLegMinutes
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

  # Hold TransectDepth while searching (isNaN handles startup before first publish).
  aggregate Search {
    run while (
      isNaN ( customUri "_.InLeg" )
      or ( customUri "_.InLeg" < 1 count )
    )

    behavior Guidance:DepthEnvelope {
      run in parallel
      set minDepth = MinSearchDepth
      set maxDepth = MaxSearchDepth
      set downPitch = YoYoDownPitch
      set upPitch = YoYoUpPitch
    }

    behavior Guidance:Pitch {
      run in parallel
      set depth = TransectDepth
    }
  }

  # Declared above Lap so its rudder outranks the active Waypoint.
  aggregate Leg {
    run while ( customUri "_.InLeg" >= 1 count )

    behavior Guidance:Pitch {
      run in parallel
      set depth = LegDepth
    }

    # forceUpdate: re-read LegRudder every tick as the backseat updates it.
    behavior Guidance:Point {
      run in parallel
      set forceUpdate = true
      set rudderAngle = LegRudder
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
