from typing import Any, NamedTuple

from chip.tlv import (
    INT8_MAX,
    INT8_MIN,
    INT16_MAX,
    INT16_MIN,
    INT32_MAX,
    INT32_MIN,
    INT64_MAX,
    INT64_MIN,
    UINT8_MAX,
    UINT16_MAX,
    UINT32_MAX,
    UINT64_MAX,
)
from majordom_integration_sdk.schemas.device import DeviceCategory
from majordom_integration_sdk.schemas.parameter import (
    ParameterDataType,
    ParameterRole,
    ParameterUnit,
    ParameterVisibility,
)

from .matter_spec_ha import MATTER_HA_ATTRIBUTE_UX

# A device type's category, by its number in the Matter Device Library. Not here: the utility types every node may list
# beside its own (root node, power source, OTA, bridged node, secondary network interface, electrical sensor)
CATEGORIES: dict[int, DeviceCategory] = {
    0x0100: DeviceCategory.light,  # on/off light
    0x0101: DeviceCategory.light,  # dimmable light
    0x0103: DeviceCategory.light,  # on/off light switch
    0x0104: DeviceCategory.light,  # dimmer switch
    0x0105: DeviceCategory.light,  # color dimmer switch
    0x010C: DeviceCategory.light,  # color temperature light
    0x010D: DeviceCategory.light,  # extended color light
    0x002B: DeviceCategory.climate,  # fan
    0x002C: DeviceCategory.climate,  # air quality sensor
    0x002D: DeviceCategory.climate,  # air purifier
    0x0072: DeviceCategory.climate,  # room air conditioner
    0x0300: DeviceCategory.climate,  # heating/cooling unit
    0x0301: DeviceCategory.climate,  # thermostat
    0x0302: DeviceCategory.climate,  # temperature sensor
    0x0307: DeviceCategory.climate,  # humidity sensor
    0x0309: DeviceCategory.climate,  # heat pump
    0x050F: DeviceCategory.climate,  # water heater
    0x0022: DeviceCategory.multimedia,  # speaker
    0x0023: DeviceCategory.multimedia,  # casting video player
    0x0024: DeviceCategory.multimedia,  # content app
    0x0028: DeviceCategory.multimedia,  # basic video player
    0x0029: DeviceCategory.multimedia,  # casting video client
    0x002A: DeviceCategory.multimedia,  # video remote control
    0x000A: DeviceCategory.security,  # door lock
    0x000B: DeviceCategory.security,  # door lock controller
    0x0015: DeviceCategory.security,  # contact sensor
    0x0202: DeviceCategory.security,  # window covering
    0x0203: DeviceCategory.security,  # window covering controller
    0x0044: DeviceCategory.sensors,  # rain sensor
    0x0106: DeviceCategory.sensors,  # light sensor
    0x0107: DeviceCategory.sensors,  # occupancy sensor
    0x0305: DeviceCategory.sensors,  # pressure sensor
    0x0306: DeviceCategory.sensors,  # flow sensor
    0x0850: DeviceCategory.sensors,  # on/off sensor
    0x0076: DeviceCategory.fire_protection,  # smoke/CO alarm
    0x0041: DeviceCategory.leak_protection,  # water freeze detector
    0x0042: DeviceCategory.leak_protection,  # water valve
    0x0043: DeviceCategory.leak_protection,  # water leak detector
    0x000E: DeviceCategory.other,  # aggregator (a bridge)
    0x000F: DeviceCategory.other,  # generic switch
    0x0017: DeviceCategory.other,  # solar power
    0x0018: DeviceCategory.other,  # battery storage
    0x0027: DeviceCategory.other,  # mode select
    0x0070: DeviceCategory.other,  # refrigerator
    0x0071: DeviceCategory.other,  # temperature controlled cabinet
    0x0073: DeviceCategory.other,  # laundry washer
    0x0074: DeviceCategory.other,  # robotic vacuum cleaner
    0x0075: DeviceCategory.other,  # dishwasher
    0x0077: DeviceCategory.other,  # cook surface
    0x0078: DeviceCategory.other,  # cooktop
    0x0079: DeviceCategory.other,  # microwave oven
    0x007A: DeviceCategory.other,  # extractor hood
    0x007B: DeviceCategory.other,  # oven
    0x007C: DeviceCategory.other,  # laundry dryer
    0x0090: DeviceCategory.other,  # network infrastructure manager
    0x0091: DeviceCategory.other,  # thread border router
    0x0303: DeviceCategory.other,  # pump
    0x0304: DeviceCategory.other,  # pump controller
    0x050C: DeviceCategory.other,  # EV charger
    0x050D: DeviceCategory.other,  # device energy management
    0x0840: DeviceCategory.other,  # control bridge
}

# On/off and dimmable plugs and mounted controls. What they drive may be a garage door: with no category the app tells
# it by the name
LOAD_SWITCHES: set[int] = {0x010A, 0x010B, 0x010F, 0x0110}

SYSTEM_CLUSTERS: set[int] = {
    0x3,  # Identify
    0x4,  # Groups
    0x5,  # Scenes
    0x1D,  # Descriptor
    0x1E,  # Binding
    0x1F,  # AccessControl
    0x25,  # Actions
    0x28,  # BasicInformation
    0x29,  # OtaSoftwareUpdateProvider
    0x2A,  # OtaSoftwareUpdateRequestor
    0x2B,  # LocalizationConfiguration
    0x2C,  # TimeFormatLocalization
    0x2D,  # UnitLocalization
    0x2E,  # PowerSourceConfiguration
    0x9C,  # PowerTopology
    0x30,  # GeneralCommissioning
    0x31,  # NetworkCommissioning
    0x32,  # DiagnosticLogs
    0x33,  # GeneralDiagnostics
    0x34,  # SoftwareDiagnostics
    0x35,  # ThreadNetworkDiagnostics
    0x36,  # WiFiNetworkDiagnostics
    0x37,  # EthernetNetworkDiagnostics
    0x38,  # TimeSynchronization
    0x3C,  # AdministratorCommissioning
    0x3E,  # OperationalCredentials
    0x3F,  # GroupKeyManagement
    0x40,  # FixedLabel
    0x41,  # UserLabel
    0x62,  # ScenesManagement
    0x46,  # IcdManagement
    0x451,  # WiFiNetworkManagement
    0x452,  # ThreadBorderRouterManagement
    0x453,  # ThreadNetworkDirectory
    0x752,  # JointFabricDatastore
    0x753,  # JointFabricAdministrator
    0x801,  # TlsCertificateManagement
    0x802,  # TlsClientManagement
    0xFFF1FC05,  # UnitTesting
}

# Clusters derived from the spec's Mode Base: CurrentMode is set by ChangeToMode to one of the device's SupportedModes.
MODE_CLUSTERS: tuple[int, ...] = (
    0x49,  # OvenMode
    0x51,  # LaundryWasherMode
    0x52,  # RefrigeratorAndTemperatureControlledCabinetMode
    0x54,  # RvcRunMode
    0x55,  # RvcCleanMode
    0x59,  # DishwasherMode
    0x9D,  # EnergyEvseMode
    0x9E,  # WaterHeaterMode
    0x9F,  # DeviceEnergyManagementMode
)

# Commands hidden on otherwise user-facing clusters.
SYSTEM_COMMANDS: set[tuple[int, int]] = {
    (0x101, 0x28),  # DoorLock.SetAliroReaderConfig (Aliro crypto material, like the Aliro* attributes)
    (0x101, 0x29),  # DoorLock.ClearAliroReaderConfig
    # Sent through their cluster's control attribute (see WRITE_COMMANDS), which a device has whenever it has them
    (0x006, 0x0),
    (0x006, 0x1),
    (0x006, 0x2),  # OnOff Off / On / Toggle
    (0x008, 0x0),
    (0x008, 0x4),  # LevelControl MoveToLevel / MoveToLevelWithOnOff
    (0x300, 0x0),
    (0x300, 0x3),
    (0x300, 0x6),
    (0x300, 0x7),
    (0x300, 0xA),  # ColorControl MoveToHue / MoveToSaturation / hue+sat / color / MoveToColorTemperature
    (0x102, 0x5),
    (0x102, 0x8),  # WindowCovering GoToLiftPercentage / GoToTiltPercentage
    *((cluster_id, 0x0) for cluster_id in MODE_CLUSTERS),  # ChangeToMode
    (0x050, 0x0),  # ModeSelect ChangeToMode
    (0x056, 0x0),  # TemperatureControl SetTemperature
    (0x507, 0x0),  # MediaInput SelectInput
    (0x50B, 0x0),  # AudioOutput SelectOutput
}

SYSTEM_ATTRIBUTES: set[int] = {
    0x0000FFF8,  # generatedCommandList
    0x0000FFF9,  # acceptedCommandList
    0x0000FFFA,  # eventList
    0x0000FFFB,  # attributeList
    0x0000FFFC,  # featureMap
    0x0000FFFD,  # clusterRevision
}


class ValueRange(NamedTuple):
    min: int
    max: int


MIN_MAX_VALUE: dict[str, ValueRange] = {
    "Unsigned Integer 1-byte value": ValueRange(0, UINT8_MAX),
    "Unsigned Integer 2-byte value": ValueRange(0, UINT16_MAX),
    "Unsigned Integer 4-byte value": ValueRange(0, UINT32_MAX),
    "Unsigned Integer 8-byte value": ValueRange(0, UINT64_MAX),
    "Signed Integer 1-byte value": ValueRange(INT8_MIN, INT8_MAX),
    "Signed Integer 2-byte value": ValueRange(INT16_MIN, INT16_MAX),
    "Signed Integer 4-byte value": ValueRange(INT32_MIN, INT32_MAX),
    "Signed Integer 8-byte value": ValueRange(INT64_MIN, INT64_MAX),
}


class AttributeKey(NamedTuple):
    """Identifies a single attribute on a cluster — the shared dict key shape for
    ATTRIBUTE_UNITS / ATTRIBUTE_SCALE / ATTRIBUTE_MIN_STEPS below."""

    cluster_id: int
    attribute_id: int


ATTRIBUTE_UNITS: dict[AttributeKey, ParameterUnit] = {
    AttributeKey(0x8, 0x0): ParameterUnit.percentage,  # LevelControl.CurrentLevel
    AttributeKey(0x102, 0x8): ParameterUnit.percentage,  # WindowCovering.LiftPercentage
    AttributeKey(0x102, 0x9): ParameterUnit.percentage,  # WindowCovering.TiltPercentage
    AttributeKey(0x201, 0x0): ParameterUnit.celsius,  # Thermostat.LocalTemperature
    AttributeKey(0x201, 0x11): ParameterUnit.celsius,  # Thermostat.OccupiedCoolingSetpoint
    AttributeKey(0x201, 0x12): ParameterUnit.celsius,  # Thermostat.OccupiedHeatingSetpoint
    AttributeKey(0x202, 0x2): ParameterUnit.percentage,  # FanControl.PercentSetting
    AttributeKey(0x202, 0x3): ParameterUnit.percentage,  # FanControl.PercentCurrent
    AttributeKey(
        0x300, 0x0
    ): ParameterUnit.arcdegree,  # ColorControl.CurrentHue (raw 0-254, degrees = value * 360 / 254)
    AttributeKey(0x300, 0x1): ParameterUnit.percentage,  # ColorControl.CurrentSaturation
    AttributeKey(0x300, 0x7): ParameterUnit.mired,  # ColorControl.ColorTemperatureMireds
    AttributeKey(0x404, 0x0): ParameterUnit.m3h,  # FlowMeasurement.MeasuredValue (deci-m3/h, see scale)
    AttributeKey(0x400, 0x0): ParameterUnit.lux,  # IlluminanceMeasurement.MeasuredValue
    AttributeKey(0x402, 0x0): ParameterUnit.celsius,  # TemperatureMeasurement.MeasuredValue
    AttributeKey(0x405, 0x0): ParameterUnit.percentage,  # RelativeHumidityMeasurement.MeasuredValue
    AttributeKey(0x40C, 0x0): ParameterUnit.ppm,  # CarbonMonoxideMeasurement.MeasuredValue
    AttributeKey(0x40D, 0x0): ParameterUnit.ppm,  # CarbonDioxideMeasurement.MeasuredValue
    # Pm25Measurement.MeasuredValue: unit is device-configured (mass or molar concentration,
    # via the cluster's MeasurementUnit attribute) — not necessarily ppm. Left unmapped
    # (defaults to plain) rather than asserting a possibly-wrong unit.
    AttributeKey(0x56, 0x0): ParameterUnit.celsius,  # TemperatureControl.TemperatureSetpoint
    AttributeKey(0x5F, 0x0): ParameterUnit.second,  # MicrowaveOvenControl.CookTime
    AttributeKey(0x5F, 0x2): ParameterUnit.percentage,  # MicrowaveOvenControl.PowerSetting
    AttributeKey(0x90, 0x8): ParameterUnit.watt,  # ElectricalPowerMeasurement.ActivePower (raw mW, see ATTRIBUTE_SCALE)
    AttributeKey(0x90, 0x4): ParameterUnit.volt,  # ElectricalPowerMeasurement.Voltage (raw mV, see ATTRIBUTE_SCALE)
    AttributeKey(
        0x90, 0x5
    ): ParameterUnit.ampere,  # ElectricalPowerMeasurement.ActiveCurrent (raw mA, see ATTRIBUTE_SCALE)
    AttributeKey(
        0x91,
        0x1,
        # ElectricalEnergyMeasurement.CumulativeEnergyImported (struct; .energy in mWh, see ATTRIBUTE_SCALE)
    ): ParameterUnit.kwh,
    AttributeKey(
        0x403, 0x0
    ): ParameterUnit.pascal,  # PressureMeasurement.MeasuredValue (raw deci-kPa, see ATTRIBUTE_SCALE)
    AttributeKey(0x2F, 0xC): ParameterUnit.percentage,  # PowerSource.BatPercentRemaining
    # The remaining temperatures (scaled below); Outdoor/Calibration/OccupiedSetback get celsius from the HA harvest.
    AttributeKey(0x201, 0x3): ParameterUnit.celsius,  # Thermostat.AbsMinHeatSetpointLimit
    AttributeKey(0x201, 0x4): ParameterUnit.celsius,  # Thermostat.AbsMaxHeatSetpointLimit
    AttributeKey(0x201, 0x5): ParameterUnit.celsius,  # Thermostat.AbsMinCoolSetpointLimit
    AttributeKey(0x201, 0x6): ParameterUnit.celsius,  # Thermostat.AbsMaxCoolSetpointLimit
    AttributeKey(0x201, 0x13): ParameterUnit.celsius,  # Thermostat.UnoccupiedCoolingSetpoint
    AttributeKey(0x201, 0x14): ParameterUnit.celsius,  # Thermostat.UnoccupiedHeatingSetpoint
    AttributeKey(0x201, 0x15): ParameterUnit.celsius,  # Thermostat.MinHeatSetpointLimit
    AttributeKey(0x201, 0x16): ParameterUnit.celsius,  # Thermostat.MaxHeatSetpointLimit
    AttributeKey(0x201, 0x17): ParameterUnit.celsius,  # Thermostat.MinCoolSetpointLimit
    AttributeKey(0x201, 0x18): ParameterUnit.celsius,  # Thermostat.MaxCoolSetpointLimit
    AttributeKey(0x201, 0x19): ParameterUnit.celsius,  # Thermostat.MinSetpointDeadBand
    AttributeKey(0x201, 0x31): ParameterUnit.celsius,  # Thermostat.SetpointChangeAmount
    AttributeKey(0x201, 0x35): ParameterUnit.celsius,  # Thermostat.OccupiedSetbackMin
    AttributeKey(0x201, 0x36): ParameterUnit.celsius,  # Thermostat.OccupiedSetbackMax
    AttributeKey(0x201, 0x37): ParameterUnit.celsius,  # Thermostat.UnoccupiedSetback
    AttributeKey(0x201, 0x38): ParameterUnit.celsius,  # Thermostat.UnoccupiedSetbackMin
    AttributeKey(0x201, 0x39): ParameterUnit.celsius,  # Thermostat.UnoccupiedSetbackMax
    AttributeKey(0x201, 0x3A): ParameterUnit.celsius,  # Thermostat.EmergencyHeatDelta
    AttributeKey(0x201, 0x46): ParameterUnit.celsius,  # Thermostat.ACCoilTemperature
    AttributeKey(0x56, 0x1): ParameterUnit.celsius,  # TemperatureControl.MinTemperature
    AttributeKey(0x56, 0x2): ParameterUnit.celsius,  # TemperatureControl.MaxTemperature
    AttributeKey(0x56, 0x3): ParameterUnit.celsius,  # TemperatureControl.Step
    AttributeKey(0x402, 0x1): ParameterUnit.celsius,  # TemperatureMeasurement.MinMeasuredValue
    AttributeKey(0x402, 0x2): ParameterUnit.celsius,  # TemperatureMeasurement.MaxMeasuredValue
    AttributeKey(0x402, 0x3): ParameterUnit.celsius,  # TemperatureMeasurement.Tolerance
}

# Matter's names that say too little on a screen, where the app shows them as they are.
ATTRIBUTE_NAMES: dict[AttributeKey, str] = {
    AttributeKey(0x54, 0x1): "RunMode",  # RvcRunMode.CurrentMode
    AttributeKey(0x55, 0x1): "CleanMode",  # RvcCleanMode.CurrentMode
    AttributeKey(0x2F, 0xC): "BatteryLevel",  # PowerSource.BatPercentRemaining
}

# Multiplier applied to a raw attribute value to convert it into ATTRIBUTE_UNITS' base unit
# (e.g. Matter reports power in mW; watt is the base unit, so scale = 0.001).
ATTRIBUTE_SCALE: dict[AttributeKey, float] = {
    AttributeKey(0x2F, 0xC): 0.5,  # PowerSource.BatPercentRemaining: half percent -> percent
    AttributeKey(0x90, 0x8): 0.001,  # ElectricalPowerMeasurement.ActivePower: mW -> W
    AttributeKey(0x90, 0x4): 0.001,  # ElectricalPowerMeasurement.Voltage: mV -> V
    AttributeKey(0x90, 0x5): 0.001,  # ElectricalPowerMeasurement.ActiveCurrent: mA -> A
    AttributeKey(0x91, 0x1): 1e-6,  # ElectricalEnergyMeasurement.CumulativeEnergyImported: mWh -> kWh
    AttributeKey(0x404, 0x0): 0.1,  # FlowMeasurement.MeasuredValue: deci-m3/h -> m3/h
    AttributeKey(0x403, 0x0): 100,  # PressureMeasurement.MeasuredValue: deci-kPa -> Pa
    # Matter's int16 temperatures are 0.01 °C; the 8-bit Signed/UnsignedTemperature ones are 0.1 °C.
    AttributeKey(0x201, 0x0): 0.01,  # Thermostat.LocalTemperature
    AttributeKey(0x201, 0x1): 0.01,  # Thermostat.OutdoorTemperature
    AttributeKey(0x201, 0x3): 0.01,  # Thermostat.AbsMinHeatSetpointLimit
    AttributeKey(0x201, 0x4): 0.01,  # Thermostat.AbsMaxHeatSetpointLimit
    AttributeKey(0x201, 0x5): 0.01,  # Thermostat.AbsMinCoolSetpointLimit
    AttributeKey(0x201, 0x6): 0.01,  # Thermostat.AbsMaxCoolSetpointLimit
    AttributeKey(0x201, 0x10): 0.1,  # Thermostat.LocalTemperatureCalibration (int8)
    AttributeKey(0x201, 0x11): 0.01,  # Thermostat.OccupiedCoolingSetpoint
    AttributeKey(0x201, 0x12): 0.01,  # Thermostat.OccupiedHeatingSetpoint
    AttributeKey(0x201, 0x13): 0.01,  # Thermostat.UnoccupiedCoolingSetpoint
    AttributeKey(0x201, 0x14): 0.01,  # Thermostat.UnoccupiedHeatingSetpoint
    AttributeKey(0x201, 0x15): 0.01,  # Thermostat.MinHeatSetpointLimit
    AttributeKey(0x201, 0x16): 0.01,  # Thermostat.MaxHeatSetpointLimit
    AttributeKey(0x201, 0x17): 0.01,  # Thermostat.MinCoolSetpointLimit
    AttributeKey(0x201, 0x18): 0.01,  # Thermostat.MaxCoolSetpointLimit
    AttributeKey(0x201, 0x19): 0.1,  # Thermostat.MinSetpointDeadBand (int8)
    AttributeKey(0x201, 0x31): 0.01,  # Thermostat.SetpointChangeAmount (TemperatureDifference)
    AttributeKey(0x201, 0x34): 0.1,  # Thermostat.OccupiedSetback (uint8)
    AttributeKey(0x201, 0x35): 0.1,  # Thermostat.OccupiedSetbackMin (uint8)
    AttributeKey(0x201, 0x36): 0.1,  # Thermostat.OccupiedSetbackMax (uint8)
    AttributeKey(0x201, 0x37): 0.1,  # Thermostat.UnoccupiedSetback (uint8)
    AttributeKey(0x201, 0x38): 0.1,  # Thermostat.UnoccupiedSetbackMin (uint8)
    AttributeKey(0x201, 0x39): 0.1,  # Thermostat.UnoccupiedSetbackMax (uint8)
    AttributeKey(0x201, 0x3A): 0.1,  # Thermostat.EmergencyHeatDelta (uint8)
    AttributeKey(0x201, 0x46): 0.01,  # Thermostat.ACCoilTemperature
    AttributeKey(0x56, 0x0): 0.01,  # TemperatureControl.TemperatureSetpoint
    AttributeKey(0x56, 0x1): 0.01,  # TemperatureControl.MinTemperature
    AttributeKey(0x56, 0x2): 0.01,  # TemperatureControl.MaxTemperature
    AttributeKey(0x56, 0x3): 0.01,  # TemperatureControl.Step
    AttributeKey(0x402, 0x0): 0.01,  # TemperatureMeasurement.MeasuredValue
    AttributeKey(0x402, 0x1): 0.01,  # TemperatureMeasurement.MinMeasuredValue
    AttributeKey(0x402, 0x2): 0.01,  # TemperatureMeasurement.MaxMeasuredValue
    AttributeKey(0x402, 0x3): 0.01,  # TemperatureMeasurement.Tolerance
}


ATTRIBUTE_MIN_STEPS: dict[AttributeKey, int | float] = {
    AttributeKey(0x0008, 0x0000): 1,  # CurrentLevel (uint8, 0-254)
    AttributeKey(0x0300, 0x0000): 1,  # CurrentHue (verified: id 0x0000, uint8, step 1)
    AttributeKey(0x0300, 0x0001): 1,  # CurrentSaturation (verified: id 0x0001, uint8, step 1)
    AttributeKey(0x0300, 0x0007): 1,  # ColorTemperatureMireds (verified: id 0x0007, uint16, step 1)
    AttributeKey(0x0201, 0x0010): 0.1,  # LocalTemperatureCalibration (SignedTemperature, -2.5°C to 2.5°C)
    AttributeKey(0x0201, 0x0011): 0.01,  # OccupiedCoolingSetpoint (temperature type, 0.01°C resolution)
    AttributeKey(0x0201, 0x0012): 0.01,  # OccupiedHeatingSetpoint (temperature type, 0.01°C resolution)
    AttributeKey(0x0201, 0x0013): 0.01,  # UnoccupiedCoolingSetpoint (temperature type, 0.01°C resolution)
    AttributeKey(0x0201, 0x0014): 0.01,  # UnoccupiedHeatingSetpoint (temperature type, 0.01°C resolution)
    AttributeKey(0x0201, 0x0015): 0.01,  # MinHeatSetpointLimit (temperature type, 0.01°C resolution)
    AttributeKey(0x0201, 0x0016): 0.01,  # MaxHeatSetpointLimit (temperature type, 0.01°C resolution)
    AttributeKey(0x0201, 0x0017): 0.01,  # MinCoolSetpointLimit (temperature type, 0.01°C resolution)
    AttributeKey(0x0201, 0x0018): 0.01,  # MaxCoolSetpointLimit (temperature type, 0.01°C resolution)
    AttributeKey(0x0201, 0x0019): 0.1,  # MinSetpointDeadBand (SignedTemperature, 0.1°C resolution)
    AttributeKey(0x0201, 0x0034): 0.1,  # OccupiedSetback (UnsignedTemperature, 0.1°C resolution)
    AttributeKey(0x0201, 0x0037): 0.1,  # UnoccupiedSetback (UnsignedTemperature, 0.1°C resolution)
    AttributeKey(
        0x0056, 0x0000
    ): 0.01,  # TemperatureSetpoint (temperature type; the device's Step wins, see METADATA_SOURCES)
    AttributeKey(0x0402, 0x0000): 0.01,  # MeasuredValue (temperature type, 0.01°C resolution)
    AttributeKey(0x0405, 0x0000): 0.01,  # MeasuredValue (0.01% resolution)
    AttributeKey(0x0403, 0x0000): 10,  # MeasuredValue (raw step 0.1 deci-kPa, scaled x100 to Pa -> 10 Pa)
    AttributeKey(0x005F, 0x0002): 10,  # PowerSetting (percent; the device's PowerStep wins, see METADATA_SOURCES)
    AttributeKey(0x0102, 0x0008): 1,  # CurrentPositionLiftPercentage (plain percent 0-100, not Percent100ths)
    AttributeKey(0x0102, 0x0009): 1,  # CurrentPositionTiltPercentage (plain percent 0-100, not Percent100ths)
    AttributeKey(0x0102, 0x000B): 0.01,  # TargetPositionLiftPercent100ths (percent100ths, 0.01%)
    AttributeKey(0x0102, 0x000C): 0.01,  # TargetPositionTiltPercent100ths (percent100ths, 0.01%)
}


# The spec's limits where they are tighter than the attribute's wire type.
ATTRIBUTE_RANGES: dict[AttributeKey, ValueRange] = {
    AttributeKey(0x300, 0x0): ValueRange(0, 254),  # ColorControl.CurrentHue
    AttributeKey(0x300, 0x1): ValueRange(0, 254),  # ColorControl.CurrentSaturation
    AttributeKey(0x02F, 0xC): ValueRange(0, 200),  # PowerSource.BatPercentRemaining
    AttributeKey(0x102, 0x8): ValueRange(0, 100),  # WindowCovering.CurrentPositionLiftPercentage
    AttributeKey(0x102, 0x9): ValueRange(0, 100),  # WindowCovering.CurrentPositionTiltPercentage
    AttributeKey(0x202, 0x2): ValueRange(0, 100),  # FanControl.PercentSetting
    AttributeKey(0x202, 0x3): ValueRange(0, 100),  # FanControl.PercentCurrent
    AttributeKey(0x05F, 0x0): ValueRange(1, 86400),  # MicrowaveOvenControl.CookTime (the device's MaxCookTime wins)
    AttributeKey(0x05F, 0x2): ValueRange(10, 100),  # MicrowaveOvenControl.PowerSetting (its Min/MaxPower win)
}


class MetadataSource(NamedTuple):
    """Sibling attributes whose runtime VALUES provide a parameter's min/max/step — the device's own
    limit attributes (the ones we hide from the UI as metadata). Priority 1 in the resolver:
    runtime sibling value > spec table > wire-type default."""

    min_attr: int | None = None
    max_attr: int | None = None
    step_attr: int | None = None


METADATA_SOURCES: dict[AttributeKey, MetadataSource] = {
    AttributeKey(0x008, 0x00): MetadataSource(0x02, 0x03),  # LevelControl.CurrentLevel <- Min/MaxLevel
    AttributeKey(0x402, 0x00): MetadataSource(0x01, 0x02),  # TemperatureMeasurement <- Min/MaxMeasuredValue
    AttributeKey(0x405, 0x00): MetadataSource(0x01, 0x02),  # RelativeHumidity <- Min/MaxMeasuredValue
    AttributeKey(0x400, 0x00): MetadataSource(0x01, 0x02),  # Illuminance <- Min/MaxMeasuredValue
    AttributeKey(0x403, 0x00): MetadataSource(0x01, 0x02),  # Pressure <- Min/MaxMeasuredValue
    AttributeKey(0x404, 0x00): MetadataSource(0x01, 0x02),  # Flow <- Min/MaxMeasuredValue
    AttributeKey(0x201, 0x11): MetadataSource(0x05, 0x06),  # OccupiedCoolingSetpoint <- AbsMin/MaxCoolSetpointLimit
    AttributeKey(0x201, 0x12): MetadataSource(0x03, 0x04),  # OccupiedHeatingSetpoint <- AbsMin/MaxHeatSetpointLimit
    AttributeKey(0x300, 0x07): MetadataSource(0x400B, 0x400C),  # ColorTemperatureMireds <- physical min/max mireds
    AttributeKey(0x056, 0x00): MetadataSource(0x01, 0x02, 0x03),  # TemperatureSetpoint <- Min/MaxTemperature, Step
    AttributeKey(0x05F, 0x00): MetadataSource(max_attr=0x01),  # CookTime <- MaxCookTime
    AttributeKey(0x05F, 0x02): MetadataSource(0x03, 0x04, 0x05),  # PowerSetting <- Min/MaxPower, PowerStep
}


FIELD_TYPE_TO_DATA_TYPE: dict[type, ParameterDataType] = {
    bool: ParameterDataType.bool,
    int: ParameterDataType.integer,
    float: ParameterDataType.decimal,
    str: ParameterDataType.string,
    bytes: ParameterDataType.data,
}


class ScaledField(NamedTuple):
    """A command field sent in a scaled wire unit, like ATTRIBUTE_SCALE: the user enters (and
    default_params give) `unit`; the wire value is that divided by `scale`."""

    unit: ParameterUnit
    scale: float


COMMAND_FIELD_SCALE: dict[tuple[int, int, str], ScaledField] = {
    (0x56, 0x0, "targetTemperature"): ScaledField(ParameterUnit.celsius, 0.01),  # TemperatureControl.SetTemperature
    (0x201, 0x0, "amount"): ScaledField(ParameterUnit.celsius, 0.1),  # Thermostat.SetpointRaiseLower
    # WindowCovering.GoToLiftPercentage, in percent like CurrentPositionLiftPercentage (see WRITE_COMMANDS)
    (0x102, 0x5, "liftPercent100thsValue"): ScaledField(ParameterUnit.percentage, 0.01),
    (0x102, 0x8, "tiltPercent100thsValue"): ScaledField(ParameterUnit.percentage, 0.01),  # the same for tilt
}

# `bytes` command fields the user types as text: a UTF-8 `string` instead of base64 `data`.
TEXT_BYTES_FIELDS: set[tuple[int, int, str]] = {
    (0x101, 0x00, "PINCode"),  # DoorLock.LockDoor
    (0x101, 0x01, "PINCode"),  # DoorLock.UnlockDoor
    (0x101, 0x03, "PINCode"),  # DoorLock.UnlockWithTimeout
    (0x101, 0x27, "PINCode"),  # DoorLock.UnboltDoor
    (0x101, 0x22, "credentialData"),  # DoorLock.SetCredential (a PIN; RFID/biometrics are enrolled at the lock)
    (0x802, 0x00, "hostname"),  # TlsClientManagement.ProvisionEndpoint
}


# --- Visibility curation (see docs/device-integration/parameter-ux recipe) ------------
# The mapper defaults a read-only attribute to `system` (hidden) and only promotes it to `user`
# if it's an explicitly curated live reading (USER_READINGS). Writable attributes default to
# `setting`, promoted to `user` only if they're an everyday control (EVERYDAY_CONTROL_ATTRIBUTES).
# This inverts the old "every read-only -> user" flood; anything not curated stays hidden and can
# be surfaced by the user, or added here. Bounds/capabilities/counts fall through to `system` and
# double as metadata sources (see ATTRIBUTE_MIN_STEPS / min-max resolution).

# Writable attributes that are everyday, main-surface controls (-> user) rather than
# configure-once settings.
EVERYDAY_CONTROL_ATTRIBUTES: set[AttributeKey] = {
    AttributeKey(0x202, 0x0),  # FanControl.FanMode (off/low/med/high/auto)
    AttributeKey(0x202, 0x2),  # FanControl.PercentSetting
    AttributeKey(0x202, 0x5),  # FanControl.SpeedSetting
    AttributeKey(0x201, 0x1C),  # Thermostat.SystemMode (off/heat/cool/auto)
    AttributeKey(0x201, 0x11),  # Thermostat.OccupiedCoolingSetpoint (the everyday "set the temp")
    AttributeKey(0x201, 0x12),  # Thermostat.OccupiedHeatingSetpoint
    AttributeKey(0x056, 0x00),  # TemperatureControl.TemperatureSetpoint
    AttributeKey(0x05F, 0x00),  # MicrowaveOvenControl.CookTime
    AttributeKey(0x05F, 0x02),  # MicrowaveOvenControl.PowerSetting
}

# Read-only attributes that ARE the live, everyday reading for their cluster (-> user). Anything
# read-only and NOT listed here stays `system` (bounds, capabilities, counts, diagnostics).
USER_READINGS: set[AttributeKey] = {
    AttributeKey(0x006, 0x00),  # OnOff.OnOff
    AttributeKey(0x008, 0x00),  # LevelControl.CurrentLevel
    AttributeKey(0x300, 0x00),  # ColorControl.CurrentHue (human color model)
    AttributeKey(0x300, 0x01),  # ColorControl.CurrentSaturation
    AttributeKey(0x300, 0x07),  # ColorControl.ColorTemperatureMireds
    # CurrentX/CurrentY (0x03/0x04) are the CIE machine encoding of the same colour -> system
    # (redundant with hue/sat for the user; still available to patch to user if wanted).
    AttributeKey(0x201, 0x00),  # Thermostat.LocalTemperature
    AttributeKey(0x202, 0x03),  # FanControl.PercentCurrent
    AttributeKey(0x202, 0x06),  # FanControl.SpeedCurrent (0x04 is SpeedMax, a bound -> stays system)
    AttributeKey(0x402, 0x00),  # TemperatureMeasurement.MeasuredValue
    AttributeKey(0x405, 0x00),  # RelativeHumidityMeasurement.MeasuredValue
    AttributeKey(0x400, 0x00),  # IlluminanceMeasurement.MeasuredValue
    AttributeKey(0x403, 0x00),  # PressureMeasurement.MeasuredValue
    AttributeKey(0x404, 0x00),  # FlowMeasurement.MeasuredValue
    AttributeKey(0x406, 0x00),  # OccupancySensing.Occupancy
    AttributeKey(0x045, 0x00),  # BooleanState.StateValue (contact/water leak)
    AttributeKey(0x40C, 0x00),  # CarbonMonoxideConcentrationMeasurement.MeasuredValue
    AttributeKey(0x40D, 0x00),  # CarbonDioxideConcentrationMeasurement.MeasuredValue
    AttributeKey(0x42A, 0x00),  # Pm25ConcentrationMeasurement.MeasuredValue
    AttributeKey(0x101, 0x00),  # DoorLock.LockState
    AttributeKey(0x101, 0x03),  # DoorLock.DoorState
    AttributeKey(0x102, 0x08),  # WindowCovering.CurrentPositionLiftPercentage
    AttributeKey(0x102, 0x09),  # WindowCovering.CurrentPositionTiltPercentage
    AttributeKey(0x02F, 0x0C),  # PowerSource.BatPercentRemaining
    AttributeKey(0x060, 0x04),  # OperationalState.OperationalState
    AttributeKey(0x05C, 0x00),  # SmokeCoAlarm.ExpressedState
    AttributeKey(0x05C, 0x01),  # SmokeCoAlarm.SmokeState
    AttributeKey(0x05C, 0x02),  # SmokeCoAlarm.COState
    AttributeKey(0x050, 0x03),  # ModeSelect.CurrentMode
    # Energy metering readings (the primaries; min/max/overload/phase variants stay system)
    AttributeKey(0x090, 0x04),  # ElectricalPowerMeasurement.Voltage
    AttributeKey(0x090, 0x05),  # ElectricalPowerMeasurement.ActiveCurrent
    AttributeKey(0x090, 0x08),  # ElectricalPowerMeasurement.ActivePower
    AttributeKey(0x091, 0x01),  # ElectricalEnergyMeasurement.CumulativeEnergyImported
}

# Readings of what goes on inside a device: behind the gear, whatever the harvest says.
DIAGNOSTIC_READINGS: set[AttributeKey] = {
    AttributeKey(0x02F, 0x0E),  # PowerSource.BatChargeLevel (ok / warning / critical, beside the percentage)
    AttributeKey(0x061, 0x01),  # RvcOperationalState.CurrentPhase
    AttributeKey(0x061, 0x04),  # RvcOperationalState.OperationalState: RvcRunMode is the state one sets
}

# Attribute-name prefixes that carry security material and must never be shown to the user
# (-> system regardless of role). Matter DoorLock's Aliro* attributes are cryptographic keys /
# identifiers that the current "read-only -> user" rule was leaking straight into the tap-view.
SENSITIVE_ATTRIBUTE_NAME_PREFIXES: tuple[str, ...] = ("Aliro",)

# Commands that are everyday one-tap actions (-> user). Every other command on a non-system
# cluster defaults to `setting` — advanced management (schedules, credentials, logs, calibration).
EVERYDAY_COMMANDS: set[tuple[int, int]] = {
    (0x102, 0x0),
    (0x102, 0x1),
    (0x102, 0x2),  # WindowCovering up / down / stop
    (0x101, 0x0),
    (0x101, 0x1),  # DoorLock Lock / Unlock  (credential/schedule cmds stay setting)
    (0x201, 0x0),  # Thermostat SetpointRaiseLower
    (0x060, 0x0),
    (0x060, 0x1),
    (0x060, 0x2),
    (0x060, 0x3),  # OperationalState Pause/Stop/Start/Resume
    (0x061, 0x0),
    (0x061, 0x3),
    (0x061, 0x80),  # RvcOperationalState Pause / Resume / GoHome
    (0x506, 0x0),
    (0x506, 0x1),
    (0x506, 0x2),  # MediaPlayback Play / Pause / Stop
    (0x104, 0x0),
    (0x104, 0x1),  # ClosureControl Stop / MoveTo
    (0x556, 0x0),  # Chime PlayChimeSound
    (0x081, 0x0),
    (0x081, 0x1),  # ValveConfigurationAndControl Open / Close
}


class WriteCommand(NamedTuple):
    """How a value set on a read-only state attribute reaches the device: a value in `by_value` sends that
    argument-less command; any other value sends `command_id` with the value as its `field`, plus `arguments`
    (scaled per COMMAND_FIELD_SCALE) and the current value of each `kept` field's attribute that the device has:
    fields it would otherwise reset to their defaults."""

    by_value: dict[Any, int] = {}
    command_id: int | None = None
    field: str = ""
    arguments: dict[str, Any] = {}
    kept: dict[str, AttributeKey] = {}

    def is_accepted(self, accepted_command_ids: list[int]) -> bool:
        """Whether the device takes any of these commands; an empty list means it didn't report them."""
        commands = {*self.by_value.values(), self.command_id}
        return not accepted_command_ids or not commands.isdisjoint(accepted_command_ids)

    def taps(self, accepted_command_ids: list[int]) -> bool:
        """Whether every main-parameter tap (a `by_value` value) goes through on the device."""
        return not accepted_command_ids or set(self.by_value.values()) <= set(accepted_command_ids)


_INSTANTLY = {"transitionTime": 0, "optionsMask": 0, "optionsOverride": 0}
_COOKING_PARAMETERS = {
    "cookMode": AttributeKey(0x5E, 0x1),  # MicrowaveOvenMode.CurrentMode
    "cookTime": AttributeKey(0x5F, 0x0),
    "powerSetting": AttributeKey(0x5F, 0x2),
    "wattSettingIndex": AttributeKey(0x5F, 0x7),
}

# Read-only state attributes set through their cluster's commands, so that one `control` parameter both shows the
# state and changes it (the Hub forwards commands for control parameters only); a device that accepts none of the
# commands keeps the attribute a reading. As a main parameter, the attribute's `default_value` is a two-value cycle
# (a bool cycles by itself): the Hub sends the next value, and the controller sends the command for it. A state
# outside the cycle taps to the cycle's first (lowest) value — the safer direction.
WRITE_COMMANDS: dict[AttributeKey, WriteCommand] = {
    AttributeKey(0x006, 0x0): WriteCommand({False: 0x00, True: 0x01}),  # OnOff.OnOff Off / On
    # LevelControl.CurrentLevel: WithOnOff, as a brightness set on a lamp that is off turns it on (MoveToLevel is
    # ignored while it's off)
    AttributeKey(0x008, 0x0): WriteCommand(command_id=0x04, field="level", arguments=_INSTANTLY),
    AttributeKey(0x300, 0x0): WriteCommand(  # ColorControl.CurrentHue, MoveToHue the shortest way
        command_id=0x00, field="hue", arguments={"direction": 0, **_INSTANTLY}
    ),
    AttributeKey(0x300, 0x1): WriteCommand(command_id=0x03, field="saturation", arguments=_INSTANTLY),
    AttributeKey(0x300, 0x7): WriteCommand(command_id=0x0A, field="colorTemperatureMireds", arguments=_INSTANTLY),
    # DoorLock.LockState Locked→LockDoor, Unlocked→UnlockDoor (a PIN goes with the LockDoor/UnlockDoor commands)
    AttributeKey(0x101, 0x0): WriteCommand({1: 0x00, 2: 0x01}),
    AttributeKey(0x081, 0x4): WriteCommand({0: 0x01, 1: 0x00}),  # Valve.CurrentState Closed→Close, Open→Open
    AttributeKey(0x102, 0x8): WriteCommand(  # WindowCovering.LiftPercentage 0→UpOrOpen, 100→DownOrClose, else GoTo
        {0: 0x00, 100: 0x01}, command_id=0x05, field="liftPercent100thsValue"
    ),
    AttributeKey(0x506, 0x0): WriteCommand({0: 0x00, 1: 0x01}),  # MediaPlayback.CurrentState Playing→Play, Paused→Pause
    AttributeKey(0x060, 0x4): WriteCommand({1: 0x03, 2: 0x00}),  # OperationalState Running→Resume, Paused→Pause
    AttributeKey(0x102, 0x9): WriteCommand(  # WindowCovering.TiltPercentage GoToTiltPercentage
        command_id=0x08, field="tiltPercent100thsValue"
    ),
    # CurrentMode ChangeToMode
    **{AttributeKey(c, 0x1): WriteCommand(command_id=0x00, field="newMode") for c in MODE_CLUSTERS},
    AttributeKey(0x050, 0x3): WriteCommand(command_id=0x00, field="newMode"),  # ModeSelect.CurrentMode ChangeToMode
    # TemperatureControl.TemperatureSetpoint / SelectedTemperatureLevel SetTemperature (a device has one of them)
    AttributeKey(0x056, 0x0): WriteCommand(command_id=0x00, field="targetTemperature"),
    AttributeKey(0x056, 0x4): WriteCommand(command_id=0x00, field="targetTemperatureLevel"),
    # MicrowaveOvenControl SetCookingParameters, which never starts the oven here
    **{
        key: WriteCommand(command_id=0x00, field=field, kept=_COOKING_PARAMETERS)
        for field, key in _COOKING_PARAMETERS.items()
        if key.cluster_id == 0x5F
    },
    AttributeKey(0x507, 0x1): WriteCommand(command_id=0x00, field="index"),  # MediaInput.CurrentInput SelectInput
    AttributeKey(0x50B, 0x1): WriteCommand(command_id=0x00, field="index"),  # AudioOutput.CurrentOutput SelectOutput
}
# ClosureControl.MainState: a struct position can't cycle, so it's a one-value button and the
# controller picks Stop / MoveTo from the current state (see MatterController._write_command).
CLOSURE_MAIN_STATE = AttributeKey(0x104, 0x1)
COMMAND_WRITTEN_ATTRIBUTES: set[AttributeKey] = {*WRITE_COMMANDS, CLOSURE_MAIN_STATE}

# Attributes whose options the device defines: the attribute -> its list of them, which gives the parameter its
# valid_values. An option is a struct with its own value and label, or a plain label whose index is the value.
SUPPORTED_MODES: dict[AttributeKey, int] = {
    **{AttributeKey(c, 0x1): 0x0 for c in MODE_CLUSTERS},  # CurrentMode <- SupportedModes
    AttributeKey(0x050, 0x3): 0x2,  # ModeSelect.CurrentMode <- SupportedModes
    AttributeKey(0x056, 0x4): 0x5,  # TemperatureControl.SelectedTemperatureLevel <- SupportedTemperatureLevels
    AttributeKey(0x05F, 0x7): 0x6,  # MicrowaveOvenControl.SelectedWattIndex <- SupportedWatts
    AttributeKey(0x507, 0x1): 0x0,  # MediaInput.CurrentInput <- InputList
    AttributeKey(0x50B, 0x1): 0x0,  # AudioOutput.CurrentOutput <- OutputList
}


# Arguments to send along with a main-parameter command/attribute when the parameter itself
# doesn't carry an obvious "activate" value (e.g. a mode/setpoint command). None means the
# command takes no arguments; for an attribute main parameter it's the `default_value`: an int is
# a one-value button, a set a tap cycle.
DefaultParams = dict[str, Any] | int | set[int] | None


class MainParameterSpec(NamedTuple):
    """Value of MAIN_PARAMETER_BY_CLUSTER, keyed by cluster_id: which command (or, with
    `is_attribute`, attribute) makes a sensible main_parameter for that cluster, and what
    default_params to send with it if the parameter has no obvious "activate" value. Iteration
    order is priority order — the first cluster below that's present on the device wins.
    `fallback` is tried when the device lacks this one (an optional attribute or command).
    `mode_tags` make a mode attribute's cycle out of the first of its SUPPORTED_MODES carrying each
    tag; a device without one of them lacks this main parameter."""

    command_or_attribute_id: int
    default_params: DefaultParams
    is_attribute: bool = False
    fallback: "MainParameterSpec | None" = None
    mode_tags: tuple[int, ...] = ()


MAIN_PARAMETER_BY_CLUSTER: dict[int, MainParameterSpec] = {
    0x00000006: MainParameterSpec(0x00000000, None, is_attribute=True),  # OnOff.OnOff, a bool: a tap flips it
    # Thermostat intentionally has NO one-tap: "raise or lower?" isn't a sensible tile action —
    # tapping a thermostat should open its screen, not nudge a setpoint blind. TemperatureControl (ovens, fridges) too.
    0x00000202: MainParameterSpec(0x00000000, {0x00, 0x04}, is_attribute=True),  # FanControl.FanMode Off↔On
    # RvcRunMode.CurrentMode Idle↔Cleaning: a tap starts a clean from idle (or the dock) and stops a running or
    # paused one; ahead of RvcOperationalState Running↔Paused, which can't start a clean
    0x00000054: MainParameterSpec(0x00000001, None, is_attribute=True, mode_tags=(0x4000, 0x4001)),
    # OperationalState pauses/resumes a running cycle and never Starts one from idle (an oven or a
    # microwave must not start in one tap); without Pause/Resume there's no main parameter.
    0x00000060: MainParameterSpec(0x00000004, {1, 2}, is_attribute=True),  # OperationalState Running↔Paused
    0x00000061: MainParameterSpec(0x00000003, None),  # RvcOperationalState.Resume
    # Unverified: OperationalState.Start wins on a Microwave Oven anyway; to verify on real devices.
    # 0x0000005F: MainParameterSpec(0x00000001, {"timeToAdd": 30}),  # MicrowaveOvenControl.AddMoreTime
    0x00000050: MainParameterSpec(0x00000003, None, is_attribute=True),  # ModeSelect.CurrentMode, through its modes
    0x00000101: MainParameterSpec(0x00000000, {1, 2}, is_attribute=True),  # DoorLock.LockState Locked↔Unlocked
    # 0x0000005C: MainParameterSpec(0x00000000, None),  # SmokeCoAlarm.SelfTestRequest
    0x00000506: MainParameterSpec(
        0x00000000,
        {0, 1},
        is_attribute=True,
        fallback=MainParameterSpec(0x00000000, None),  # MediaPlayback.Play
    ),  # MediaPlayback.CurrentState Playing↔Paused
    # Unverified: a raw remote-key sender, shadowed by OnOff/MediaPlayback; to verify on real devices.
    # 0x00000509: MainParameterSpec(0x00000000, {"keyCode": 0x44}),  # KeyPadInpud.SendKey.Play
    0x00000102: MainParameterSpec(
        0x00000008,
        {0, 100},
        is_attribute=True,
        # WindowCovering.UpOrOpen — a cover without position awareness keeps the one-way open;
        # StopMotion (0x02) only matters mid-motion, so it's not the primary action
        fallback=MainParameterSpec(0x00000000, None),
    ),  # WindowCovering.CurrentPositionLiftPercentage open↔closed
    # ClosureControl.MainState, a one-value button (Moving): MoveTo FullyClosed unless closed,
    # else FullyOpen; Stop while moving (see COMMAND_WRITTEN_ATTRIBUTES)
    0x00000104: MainParameterSpec(0x00000001, 1, is_attribute=True),
    # Unverified: one-way (EnableCharging needs current limits) and stops a car charge; to verify on real devices.
    # 0x00000099: MainParameterSpec(0x00000001, None),  # EnergyEvse.Disable
    # Unverified: mode 0 is vendor-defined and may not exist; to verify on real devices.
    # 0x0000009E: MainParameterSpec(0x00000000, {"newMode": 0}),  # WaterHeaterMode.ChangeToMode
    # Unverified: needs a WebRTC requestor session on the hub; to verify on real devices.
    # 0x00000553: MainParameterSpec(
    #     0x00000000, {"streamUsage": 0, "originatingEndpointID": 0}
    # ),  # WebRTCTransportProvider.SolicitOffer
    0x00000556: MainParameterSpec(0x00000000, None),  # Chime.PlayChimeSound
    0x00000081: MainParameterSpec(0x00000004, {0, 1}, is_attribute=True),  # Valve.CurrentState Closed↔Open
}


# --- Merged UX classification ladder (mirror of the zigbee integration; see the matter README) ---
# Matter has no runtime quirk layer, so the ladder is: our hand overrides > harvested HA judgment >
# fallback. Safety rules (system cluster, sensitive crypto material) are forced hidden on top.


class UxSpec(NamedTuple):
    visibility: ParameterVisibility
    role: ParameterRole | None = None
    unit: ParameterUnit | None = None


def _our_attribute_ux() -> dict[AttributeKey, UxSpec]:
    out: dict[AttributeKey, UxSpec] = {}
    for key in USER_READINGS:
        out[key] = UxSpec(ParameterVisibility.user, ParameterRole.sensor)
    for key in DIAGNOSTIC_READINGS:
        out[key] = UxSpec(ParameterVisibility.setting, ParameterRole.sensor)
    for key in EVERYDAY_CONTROL_ATTRIBUTES | COMMAND_WRITTEN_ATTRIBUTES:
        out[key] = UxSpec(ParameterVisibility.user, ParameterRole.control)
    return out


OUR_ATTRIBUTE_UX: dict[AttributeKey, UxSpec] = _our_attribute_ux()


def _ha_uxspec(key: AttributeKey) -> UxSpec | None:
    t = MATTER_HA_ATTRIBUTE_UX.get((key.cluster_id, key.attribute_id))
    if t is None:
        return None
    return UxSpec(ParameterVisibility(t[0]), ParameterRole(t[1]), ParameterUnit(t[2]))


# Flip once harvested coverage is validated on real devices: unmatched writable attrs then hide
# (system) instead of defaulting to a settings toggle. See the matter README (fallback).
_FALLBACK_HIDE_UNCURATED = False


def classify_attribute(
    cluster_id: int,
    attribute_id: int,
    name: str,
    *,
    writable: bool,
    in_system_cluster: bool,
) -> tuple[UxSpec, str]:
    """Resolve an attribute's (visibility, role, unit) by the priority ladder, returning the spec
    and a source tag. First match wins:

      - system cluster / sensitive crypto material -> system (safety, top priority)
      1. OUR_ATTRIBUTE_UX          — hand curation
      2. MATTER_HA_ATTRIBUTE_UX    — harvested HA entity judgment
      3. fallback policy           — writable -> setting, else system; WARNS (uncurated)
    """
    if in_system_cluster:
        return UxSpec(ParameterVisibility.system), "system-cluster"
    if name.startswith(SENSITIVE_ATTRIBUTE_NAME_PREFIXES):
        return UxSpec(ParameterVisibility.system), "sensitive"

    key = AttributeKey(cluster_id, attribute_id)
    if (spec := OUR_ATTRIBUTE_UX.get(key)) is not None:
        return spec, "ours"
    if (spec := _ha_uxspec(key)) is not None:
        return spec, "ha"

    if not _FALLBACK_HIDE_UNCURATED and writable:
        return UxSpec(ParameterVisibility.setting, ParameterRole.control), "fallback-writable"
    return UxSpec(ParameterVisibility.system), "fallback-system"
