import base64
import enum
import hashlib
import inspect
import logging
from collections.abc import Callable
from dataclasses import fields, is_dataclass
from math import floor, log10
from typing import Any, Union, get_args, get_origin, get_type_hints
from uuid import UUID

from chip.clusters.CHIPClusters import ChipClusters
from chip.clusters.ClusterObjects import ALL_ATTRIBUTES, ALL_CLUSTERS, ClusterAttributeDescriptor, ClusterCommand
from chip.clusters.Types import Nullable, NullValue
from chip.tlv import TLVReader
from majordom_integration_sdk.schemas.device import CredentialsOption, CredentialsType
from majordom_integration_sdk.schemas.parameter import (
    Parameter,
    ParameterDataType,
    ParameterRole,
    ParameterUnit,
    ParameterVisibility,
)
from matter_server.client.models.node import MatterNode, get_object_params
from matter_server.common.helpers.util import parse_value

from .matter_spec import (
    ATTRIBUTE_MIN_STEPS,
    ATTRIBUTE_NAMES,
    ATTRIBUTE_RANGES,
    ATTRIBUTE_SCALE,
    ATTRIBUTE_UNITS,
    COMMAND_FIELD_SCALE,
    COMMAND_WRITTEN_ATTRIBUTES,
    EVERYDAY_COMMANDS,
    FIELD_TYPE_TO_DATA_TYPE,
    METADATA_SOURCES,
    MIN_MAX_VALUE,
    SUPPORTED_MODES,
    SYSTEM_ATTRIBUTES,
    SYSTEM_CLUSTERS,
    SYSTEM_COMMANDS,
    TEXT_BYTES_FIELDS,
    WRITE_COMMANDS,
    AttributeKey,
    classify_attribute,
)
from .model import MatterParameter, MatterParameterIntegrationData, MatterParameterTypeEnum


def _unwrap_optional(field_type: Any) -> Any:
    """Optional[X] / Union[X, Nullable] -> X; any other generic (e.g. list[X]) stays as-is."""
    if get_origin(field_type) is not Union:
        return field_type
    args = [a for a in get_args(field_type) if a not in (type(None), Nullable)]
    return args[0] if args else field_type


def _parse_bytes(raw: Any, text: bool) -> bytes:
    """A `string` field is UTF-8 text; a `data` one is base64, as normalize_value emits it."""
    if isinstance(raw, str):
        return raw.encode("utf-8") if text else base64.b64decode(raw, validate=True)
    return bytes(raw)


def _to_wire(raw: Any, scale: float | None) -> Any:
    """The inverse of apply_attribute_scale: a display-unit number back to its wire integer."""
    if scale is None or not isinstance(raw, int | float) or isinstance(raw, bool):
        return raw
    return round(raw / scale)


class MatterMapper:
    def __init__(
        self,
        device_uuid: Callable[[str | bytes], UUID],
        parameter_uuid: Callable[[UUID, str | bytes], UUID],
    ):
        # The controller's framework UUID generators (see AbstractController). Every Matter id —
        # a device from its node/product, a discovery from its commissioning identity, a parameter
        # from its endpoint/cluster/attribute path — is derived through these, so parameters are
        # namespaced under the device and stay identical across pairing, fetch, and live reports.
        self._device_uuid = device_uuid
        self._parameter_uuid = parameter_uuid

    # -------------------------------------------------------------------------
    # Identity: Matter identifiers -> MajorDom UUIDs.
    # Single source of truth for the id string formats — keep every call site going through
    # these instead of formatting the f-strings inline.
    # -------------------------------------------------------------------------

    def discovery_uuid(self, matter_id: str) -> UUID:
        """UUID for a discovery, keyed on its (pre-commissioning) Matter identity string."""
        return self._device_uuid(matter_id)

    def device_uuid(
        self, vendor_id: int | None, product_id: int | None, serial_number: str | None, unique_id: str | None
    ) -> UUID | None:
        """Keyed on SerialNumber, else UniqueID (both survive a reset on some makers); never the node id.

        None when the node reports neither. Vendor and product ids keep serials of different makers apart.
        """
        if not (stable := (serial_number or "").strip() or (unique_id or "").strip()):
            return None
        return self._device_uuid(f"{vendor_id or 0:04x}/{product_id or 0:04x}/{stable}")

    def dac_uuid(self, dac_der: bytes) -> UUID:
        """Last identity fallback: the Device Attestation Certificate is unique per unit: no vendor/product prefix."""
        return self._device_uuid(hashlib.sha256(dac_der).digest())

    def attribute_parameter_uuid(self, physical_id: UUID, endpoint_id: int, cluster_id: int, attribute_id: int) -> UUID:
        return self._parameter_uuid(physical_id, f"attribute_{endpoint_id}/{cluster_id}/{attribute_id}")

    def command_parameter_uuid(self, physical_id: UUID, endpoint_id: int, cluster_id: int, command_id: int) -> UUID:
        return self._parameter_uuid(physical_id, f"command_{endpoint_id}/{cluster_id}/{command_id}")

    def command_field_uuid(
        self, physical_id: UUID, endpoint_id: int, cluster_id: int, command_id: int, field_name: str
    ) -> UUID:
        return self._parameter_uuid(physical_id, f"field_{endpoint_id}/{cluster_id}/{command_id}/{field_name}")

    def define_credentials_options(
        self,
        commissioning_mode: int | None = None,
        pairing_hint: int | None = None,
        pairing_instruction: str | None = None,
        is_on_network: bool = False,
    ) -> list[CredentialsType | CredentialsOption]:
        """Every credentials type this node's pairing hint bitmap says it supports —
        a device can advertise more than one simultaneously (e.g. QR and a manual code),
        so this returns all of them instead of picking just one."""
        if not commissioning_mode or commissioning_mode == 0:
            return [CredentialsType.none]

        hint = pairing_hint or 0
        instruction = (pairing_instruction or "").lower()
        options: list[CredentialsType | CredentialsOption] = []

        # Bitmask checks based on the Matter spec pairing hint bitmap.
        if is_on_network:
            options.append(CredentialsType.code.with_mask("DDDD-DDD-DDDD"))
        if hint & (0x0004 | 0x0020 | 0x0008):
            options.append(CredentialsType.qr)
        if (
            hint & (0x0002 | 0x0010) or "code" in instruction or "pin" in instruction
        ) and CredentialsType.code not in options:
            options.append(CredentialsType.code.with_mask("DDDD-DDD-DDDD"))
        # bit 0x0001 (Power Cycle Commissioning Mode) isn't representable as a
        # CredentialsType — there's no code/QR/secret majordom can collect for it —
        # so it doesn't contribute an option here.

        return options or [CredentialsType.none]

    def normalize_value(self, value: Any):
        """Convert a chip runtime value to a plain, JSON-serializable python value.

        Parameter values are pythonic now (not byte-encoded), so anything the Hub stores/sends
        must serialize cleanly — recurse into lists/dicts and drop chip's ``Nullable``/``NullValue``
        sentinels (→ ``None``); chip enums are ``IntEnum`` and already serialize as their int.
        """
        if value is NullValue or isinstance(value, Nullable):
            return None
        if isinstance(value, (list, tuple)):
            return [self.normalize_value(v) for v in value]
        if isinstance(value, dict):
            return {k: self.normalize_value(v) for k, v in value.items()}
        if is_dataclass(value) and not isinstance(value, type):
            return {f.name: self.normalize_value(getattr(value, f.name)) for f in fields(value)}
        if isinstance(value, bytes | bytearray):
            return base64.b64encode(bytes(value)).decode()
        return value

    def get_parameter_data_type_from_value(self, value: Any) -> ParameterDataType:
        """Infers ParameterDataType from a Python runtime value."""
        # Matter SDK uses a special sentinel for "no value", not Python None
        try:
            if value is NullValue or isinstance(value, Nullable):
                value = None
                return ParameterDataType.none
        except ImportError:
            pass

        if value is None:
            return ParameterDataType.none

        # bool must be checked before int because bool is a subclass of int.
        if isinstance(value, bool):
            return ParameterDataType.bool

        if isinstance(value, enum.Enum):
            return ParameterDataType.enum

        if isinstance(value, int):
            return ParameterDataType.integer

        if isinstance(value, float):
            return ParameterDataType.decimal

        if isinstance(value, str):
            return ParameterDataType.string

        if isinstance(value, (bytes, bytearray, memoryview)):
            return ParameterDataType.data

        if is_dataclass(value) or isinstance(value, dict):
            return ParameterDataType.struct

        if isinstance(value, (list, tuple, set)):
            return ParameterDataType.struct

        raise ValueError(
            f"Cannot infer ParameterDataType for value of type {type(value)!r}: {value!r}. "
            f"Extend get_parameter_data_type_from_value to handle this type explicitly."
        )

    def apply_attribute_scale(self, cluster_id: int, attribute_id: int, value: Any) -> Any:
        """Converts a raw Matter attribute value into ATTRIBUTE_UNITS' base unit, per ATTRIBUTE_SCALE.
        Unwraps the cumulative-energy struct's `energy` field before scaling, since that's the
        only scaled attribute whose SDK value isn't already a plain number."""
        scale = ATTRIBUTE_SCALE.get(AttributeKey(cluster_id, attribute_id))
        if scale is None:
            return value
        if is_dataclass(value) and hasattr(value, "energy"):
            value = value.energy
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            # Round off float noise (2183 * 0.01 = 21.830000000000002) to the scale's decimals.
            return round(value * scale, max(0, -floor(log10(scale))))
        return value

    def parse_raw_attribute(self, cluster_id: int, attribute_id: int, raw: Any) -> Any:
        """A subscription update is matter-server's raw JSON (a struct keyed by field id); parse it
        into the chip type the node holds, as MatterEndpoint.set_attribute_value does."""
        attribute_class = ALL_ATTRIBUTES.get(cluster_id, {}).get(attribute_id)
        if attribute_class is None:
            return raw
        name, attribute_type = get_object_params(ALL_CLUSTERS[cluster_id].descriptor, attribute_id)
        return parse_value(name, raw, attribute_type, attribute_class().value)

    def attribute_value(self, cluster_id: int, attribute_id: int, value: Any) -> Any:
        """A raw attribute value as the Hub stores it — one path for pairing, fetch and the subscription."""
        return self.normalize_value(self.apply_attribute_scale(cluster_id, attribute_id, value))

    def resolve_runtime_bounds(
        self, key, cluster_id: int, endpoint, name: str, default_min, default_max
    ) -> tuple[Any, Any]:
        """Metadata priority 1: override a parameter's min/max with the device's own limit
        attributes' runtime VALUES (the *_min/*_max we hide as metadata). Falls back to the passed
        defaults (spec/type) when the device doesn't report a source attribute, warning so a quirk
        or a new device that omits an expected limit shows up in the logs."""
        source = METADATA_SOURCES.get(key)
        if source is None:
            return default_min, default_max
        min_v, max_v = default_min, default_max
        for attr_id, is_min in ((source.min_attr, True), (source.max_attr, False)):
            if attr_id is None:
                continue
            raw = endpoint.get_attribute_value(cluster_id, attr_id)
            resolved = self.normalize_value(raw)
            if resolved is not None:
                if is_min:
                    min_v = resolved
                else:
                    max_v = resolved
            else:
                logging.warning(
                    f"Metadata source cluster {cluster_id:#x} attr {attr_id:#x} "
                    f"({'min' if is_min else 'max'} for {name!r}) not reported — quirk or unsupported; "
                    f"using spec/type default"
                )
        return min_v, max_v

    def resolve_runtime_step(self, key: AttributeKey, endpoint, default: int | float | None) -> int | float | None:
        """A parameter's step from the device's own step attribute (in the parameter's wire unit),
        else the spec's ATTRIBUTE_MIN_STEPS default."""
        source = METADATA_SOURCES.get(key)
        if source is None or source.step_attr is None:
            return default
        raw = self.normalize_value(endpoint.get_attribute_value(key.cluster_id, source.step_attr))
        return default if raw is None else self.apply_attribute_scale(key.cluster_id, key.attribute_id, raw)

    def supported_modes(self, endpoint, key: AttributeKey) -> list[Any]:
        """The options the device defines for an attribute (see SUPPORTED_MODES); empty for any other attribute, or a
        device that reports none."""
        if (attribute_id := SUPPORTED_MODES.get(key)) is None:
            return []
        return self.normalize_value(endpoint.get_attribute_value(key.cluster_id, attribute_id)) or []

    @staticmethod
    def mode_labels(modes: list[Any]) -> dict[int, str]:
        """Options as valid_values (value -> label): ModeOptionStructs, input or output structs, or plain labels."""
        return dict(
            (m.get("mode", m.get("index")), m.get("label", m.get("name"))) if isinstance(m, dict) else (index, str(m))
            for index, m in enumerate(modes)
        )

    def tagged_modes(self, endpoint, key: AttributeKey, tags: tuple[int, ...]) -> set[int] | None:
        """The first supported mode carrying each standard (not manufacturer) tag; None when one carries none."""
        modes = self.supported_modes(endpoint, key)
        found: set[int] = set()
        for tag in tags:
            tagged = (
                m["mode"] for m in modes if any(t["mfgCode"] is None and t["value"] == tag for t in m["modeTags"])
            )
            if (mode := next(tagged, None)) is None:
                return None
            found.add(mode)
        return found

    def get_min_max_value(self, attribute, value) -> tuple[int | None, int | None]:
        """
        Encodes the attribute value to TLV to discover its wire type,
        then looks up the valid numeric range for that type from matter_spec.
        Returns (None, None) if the type is unknown or encoding fails.
        """
        try:
            tlv_bytes = attribute.ToTLV(None, value)
            reader = TLVReader(tlv_bytes)
            reader.get()
            tlv_type = reader.decoding[0]["type"]
            return MIN_MAX_VALUE.get(tlv_type, (None, None))
        except Exception:
            return None, None

    def parse_data_for_command(self, cmd_class: type, data: dict) -> dict:
        import enum

        if not is_dataclass(cmd_class):
            raise TypeError(f"Expected a dataclass cluster-command class, got {cmd_class!r}")
        hints = get_type_hints(cmd_class)
        result = {}
        for field in fields(cmd_class):
            if field.name not in data:
                continue
            raw = data[field.name]
            field_type = _unwrap_optional(hints.get(field.name, field.type))
            key = (getattr(cmd_class, "cluster_id", None), getattr(cmd_class, "command_id", None), field.name)

            if raw is None:
                result[field.name] = NullValue
            elif isinstance(field_type, type) and issubclass(field_type, enum.Enum):
                result[field.name] = field_type(int(raw))
            elif field_type in (bytes, bytearray):
                result[field.name] = _parse_bytes(raw, key in TEXT_BYTES_FIELDS)
            else:
                scaled = COMMAND_FIELD_SCALE.get(key)
                result[field.name] = _to_wire(raw, scaled.scale if scaled else None)

        return result

    def arguments_by_name(
        self, physical_id: UUID, endpoint_id: int, cluster_id: int, command_id: int, cmd_class: type, arguments: dict
    ) -> dict:
        """A struct value is keyed by sub-parameter id (see parse_commands' `fields`), while
        `default_arguments` are keyed by field name — accept both, keyed by name."""
        if not is_dataclass(cmd_class):
            raise TypeError(f"Expected a dataclass cluster-command class, got {cmd_class!r}")
        names = {
            str(self.command_field_uuid(physical_id, endpoint_id, cluster_id, command_id, f.name)): f.name
            for f in fields(cmd_class)
        }
        return {names.get(str(key), key): value for key, value in arguments.items()}

    def parse_data_for_attribute(self, attribute_cls: type, raw: Any) -> Any:
        if raw is None:
            return NullValue

        attr_type = getattr(attribute_cls, "attribute_type", None)
        field_type = getattr(attr_type, "Type", None) if attr_type else None

        field_type = _unwrap_optional(field_type)

        if isinstance(field_type, type) and issubclass(field_type, enum.Enum):
            return field_type(int(raw))

        if field_type in (bytes, bytearray):
            return _parse_bytes(raw, text=False)

        key = AttributeKey(getattr(attribute_cls, "cluster_id", -1), getattr(attribute_cls, "attribute_id", -1))
        return _to_wire(raw, ATTRIBUTE_SCALE.get(key))

    # -------------------------------------------------------------------------
    # Node parsing: matter SDK cluster data -> MatterParameter
    # -------------------------------------------------------------------------

    def parse_commands(
        self, physical_id: UUID, endpoint_id: int, cluster_id: int, cluster, node: MatterNode
    ) -> list[MatterParameter]:
        params = []
        on_system_cluster = cluster_id in SYSTEM_CLUSTERS

        # Only process commands actually supported by this device
        accepted_command_ids: list[int] = node.get_attribute_value(endpoint_id, cluster_id, 0xFFF9) or []

        for name, command in inspect.getmembers(cluster.Commands, inspect.isclass):
            if not issubclass(command, ClusterCommand):
                continue

            # Skip response commands (server→client) — only keep client→server commands
            if not getattr(command, "is_client", True):
                continue

            command_id = getattr(command, "command_id", -1)

            # Skip commands not supported by this specific device
            if accepted_command_ids and command_id not in accepted_command_ids:
                continue

            # Command visibility: system-cluster commands hidden; everyday one-tap actions ->
            # user; every other command (schedule/credential/log management) -> setting.
            if on_system_cluster or (cluster_id, command_id) in SYSTEM_COMMANDS:
                visibility = ParameterVisibility.system
            elif (cluster_id, command_id) in EVERYDAY_COMMANDS:
                visibility = ParameterVisibility.user
            else:
                visibility = ParameterVisibility.setting

            # Reflect on dataclass fields to build typed argument descriptors
            args = []
            if is_dataclass(command):
                command_types = get_type_hints(command)
                for field in fields(command):
                    if field.name.startswith("_"):
                        continue

                    field_type = _unwrap_optional(command_types.get(field.name, field.type))
                    data_type = ParameterDataType.none
                    valid_values = None

                    # Nested structs and lists pass through as opaque JSON (name-keyed, as
                    # matter-server parses them into the typed argument)
                    if is_dataclass(field_type) or get_origin(field_type) is list:
                        data_type = ParameterDataType.data
                    elif isinstance(field_type, type):
                        if issubclass(field_type, enum.Enum):
                            data_type = ParameterDataType.enum
                            # Keys are numeric values sent to device, values are display labels
                            valid_values = {m.value: m.name for m in field_type if "unknown" not in m.name.lower()}
                        else:
                            # Exact match first, then subclass fallback (e.g. custom int wrappers)
                            matched = FIELD_TYPE_TO_DATA_TYPE.get(field_type)
                            if matched is None:
                                for candidate_type, mapped_type in FIELD_TYPE_TO_DATA_TYPE.items():
                                    if issubclass(field_type, candidate_type):
                                        matched = mapped_type
                                        break
                            if matched is not None:
                                data_type = matched

                    if (cluster_id, command_id, field.name) in TEXT_BYTES_FIELDS:
                        data_type = ParameterDataType.string
                    scaled = COMMAND_FIELD_SCALE.get((cluster_id, command_id, field.name))
                    if scaled is not None:
                        data_type = ParameterDataType.decimal

                    args.append(
                        Parameter(
                            id=self.command_field_uuid(physical_id, endpoint_id, cluster_id, command_id, field.name),
                            name=field.name,
                            data_type=data_type,
                            min_step=scaled.scale if scaled else None,
                            unit=scaled.unit if scaled else ParameterUnit.plain,
                            role=ParameterRole.control,
                            valid_values=valid_values,
                            visibility=ParameterVisibility.setting,
                            integration_data=None,
                        )
                    )

            params.append(
                MatterParameter(
                    id=self.command_parameter_uuid(physical_id, endpoint_id, cluster_id, command_id),
                    name=name,
                    data_type=ParameterDataType.struct if args else ParameterDataType.none,
                    role=ParameterRole.control,
                    visibility=visibility,
                    fields=args or None,
                    integration_data=MatterParameterIntegrationData(
                        endpoint_id=endpoint_id,
                        cluster_id=cluster_id,
                        command_id=command_id,
                        type=MatterParameterTypeEnum.command,
                    ),
                )
            )

        return params

    def parse_attributes(
        self, physical_id: UUID, endpoint_id: int, cluster_id: int, cluster, endpoint, node: MatterNode
    ) -> list[MatterParameter]:
        params = []

        # Only process attributes actually present on this device
        supported_attribute_ids: list[int] = node.get_attribute_value(endpoint_id, cluster_id, 0xFFFB) or []
        accepted_command_ids: list[int] = node.get_attribute_value(endpoint_id, cluster_id, 0xFFF9) or []

        for name, attribute in inspect.getmembers(cluster.Attributes, inspect.isclass):
            if not issubclass(attribute, ClusterAttributeDescriptor):
                continue

            attribute_id = getattr(attribute, "attribute_id", -1)

            # Skip system-level attributes (featureMap, clusterRevision, etc.)
            if attribute_id in SYSTEM_ATTRIBUTES:
                continue

            # Skip attributes not present on this specific device
            if supported_attribute_ids and attribute_id not in supported_attribute_ids:
                continue

            raw_value = endpoint.get_attribute_value(cluster_id, attribute_id)

            # Visibility (see the parameter-ux recipe in the docs). System clusters and
            # security material are always hidden. Otherwise: writable attrs are configure-once
            # `setting`s unless curated as everyday controls; read-only attrs are hidden `system`
            # unless curated as live readings (USER_READINGS). This inverts the old
            # "every read-only -> user" flood — uncurated read-onlys (bounds, capabilities, counts)
            # stay hidden and double as metadata sources; the user can still surface any of them.
            key = AttributeKey(cluster_id, attribute_id)
            writable = bool(
                ChipClusters(None)
                .GetClusterInfoById(cluster_id)
                .get("attributes", {})
                .get(attribute_id, {})
                .get("writable")
            )
            # Classification via the priority ladder (see the matter README): safety (system
            # cluster / sensitive crypto) > our hand overrides > harvested HA judgment > fallback
            # (writable -> setting, else system), which WARNS on uncurated attributes.
            spec, source = classify_attribute(
                cluster_id,
                attribute_id,
                name,
                writable=writable,
                in_system_cluster=cluster_id in SYSTEM_CLUSTERS,
            )
            visibility = spec.visibility
            role = spec.role if spec.role is not None else (ParameterRole.control if writable else ParameterRole.sensor)
            write = WRITE_COMMANDS.get(key)
            if not writable and (
                key not in COMMAND_WRITTEN_ATTRIBUTES or (write and not write.is_accepted(accepted_command_ids))
            ):
                role = ParameterRole.sensor
            if source.startswith("fallback"):
                logging.warning(
                    f"Uncurated attribute cluster {cluster_id:#x} attr {attribute_id:#x} ({name}) -> "
                    f"{visibility.value} ({source}); add to OUR_ATTRIBUTE_UX or refresh the matter-HA harvest"
                )

            valid_values = None
            attr_type = attribute.attribute_type
            if attr_type and hasattr(attr_type, "Type") and isinstance(attr_type.Type, type):
                t = attr_type.Type
                if issubclass(t, (enum.Enum, enum.Flag)):
                    # Keys are numeric values sent to device, values are display labels
                    valid_values = {m.value: m.name for m in t}
            if modes := self.supported_modes(endpoint, key):
                valid_values = self.mode_labels(modes)

            # priority 2: spec table, 3: wire-type range
            min_value, max_value = ATTRIBUTE_RANGES.get(key) or self.get_min_max_value(attribute, raw_value)
            min_value, max_value = self.resolve_runtime_bounds(  # priority 1: device's own limit attrs
                key, cluster_id, endpoint, name, min_value, max_value
            )
            min_value = self.apply_attribute_scale(cluster_id, attribute_id, min_value)
            max_value = self.apply_attribute_scale(cluster_id, attribute_id, max_value)
            value = self.apply_attribute_scale(cluster_id, attribute_id, raw_value)

            try:
                data_type = (
                    ParameterDataType.data
                    if _unwrap_optional(getattr(attr_type, "Type", None)) is bytes
                    else self.get_parameter_data_type_from_value(self.normalize_value(value))
                )
            except ValueError:
                # Value type isn't one we know how to represent yet. Skip just this attribute
                # rather than aborting the whole pairing — the device stays usable, only this
                # one parameter is unavailable.
                logging.warning(
                    f"Could not infer data type for {name} "
                    f"(cluster {cluster_id:#x}, attribute {attribute_id:#x}); skipping parameter"
                )
                continue
            if modes:
                data_type = ParameterDataType.enum

            params.append(
                MatterParameter(
                    id=self.attribute_parameter_uuid(physical_id, endpoint_id, cluster_id, attribute_id),
                    name=ATTRIBUTE_NAMES.get(key, name),
                    data_type=data_type,
                    visibility=visibility,
                    min_value=min_value,
                    max_value=max_value,
                    valid_values=valid_values,
                    min_step=self.resolve_runtime_step(key, endpoint, ATTRIBUTE_MIN_STEPS.get(key)),
                    # Our spec table wins; the harvested HA unit fills gaps it leaves plain.
                    unit=ATTRIBUTE_UNITS.get(key, spec.unit or ParameterUnit.plain),
                    role=role,
                    integration_data=MatterParameterIntegrationData(
                        endpoint_id=endpoint_id,
                        cluster_id=cluster_id,
                        attribute_id=attribute_id,
                        type=MatterParameterTypeEnum.attribute,
                    ),
                )
            )

        return params
