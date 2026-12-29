#!/usr/bin/env python3
"""Generate checked Chronicle contract artifacts from the LinkML schema."""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any, Callable

import yaml

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = ROOT / "ontology" / "chronicle.linkml.yaml"
PROBLEM_TYPES = ROOT / "ontology/problem-types.json"
STORAGE_RECORD_VALUES = ROOT / "ontology/storage-record-values.json"
STORAGE_GRAPH_TEMPLATE = ROOT / "scripts/storage-state-graph.html"
STORAGE_SERVER = ROOT / "chronicle-server/src/main/kotlin/com/openlattice/chronicle"
# The guardrails also load this script directly by file path.
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))
import local_storage_dependencies
import mobile_storage_dependencies
import storage_dependencies
import storage_graph as explorer

OPENAPI_PATH = ROOT / "chronicle-api" / "chronicle.yaml"
# Each Android flavour with a registry file gets it written from the ontology; research ships no allowlist.
ANDROID_FLAVOUR_REGISTRIES = {flavour: ROOT / f"chronicle/app/src/{flavour}/assets/approved-module-registry.json"
                              for flavour in ("amazon", "open")}
ANDROID_REGISTRY_KEYS = ("fields", "permissions", "retention", "destinations", "upload", "deletion")
SOURCE_ID_RULE = ROOT / "tests/security/ast-grep/collection-source-id-no-raw-string.yml"
COLLECTION_PLATFORMS = {"android": "AndroidCollectionSource", "ios": "IosCollectionSource"}
# Upload paths under /participant/{participantId}/<platform>/ that belong to no single selectable source. The hardware
# sensor list is reported only while a study has at least one hardware sensor on (it is no longer a setting).
OPERATIONAL_UPLOADS = {
    "android-sensor-availability": ("android/sensors/availability", "AndroidDeviceSensorAvailability",
                                    "android_sensor_availability", "android_device_sensor_availability"),
    "android-release-diagnostics": ("android/release-diagnostics", "AndroidReleaseDiagnostics",
                                    "android_upload_diagnostics", "release_spans"),
}
MOBILE_ROUTE = "/chronicle/v4/study/{studyId}/participant/{participantId}/"
FORM_WINDOW_FIXTURE = ROOT / "ontology" / "participant-form-windows.json"
PAYLOAD_FIXTURE_REGISTRY = ROOT / "chronicle-models/fixtures/payloads/registry.json"
WEB_BACKEND_GOLDENS = tuple(sorted((ROOT / "chronicle-web/src/modern/test/golden").glob("backend-*.json")))
WEB_DAY_FIXTURE = ROOT / "chronicle-web/src/modern/test/golden/exact-day-study-limits.json"
STRING_LENGTH_CASES = ROOT / "tests/security/fixtures/string-length-cases.json"
RESTORE_CHECKPOINT_TEMPLATES = tuple(sorted((ROOT / "selfhost").glob("restore-checkpoint-*.sql.template")))
RESTORE_CHECKPOINT_PARTS = {
    "CHECKPOINT_DIGEST_SQL": ROOT / "selfhost/restore-continuity-digest.sql",
    "AUTHORITIES_SCHEMA_SQL": ROOT / "selfhost/restore-authorities-schema.sql",
    "RESTRICTIONS_SCHEMA_SQL": ROOT / "selfhost/restore-restrictions-schema.sql",
    "RESTRICTIONS_VERIFICATION_SQL": ROOT / "selfhost/restore-restrictions-verify.sql",
    "RESTORE_CONTINUITY_CONTRACT_VERSION": ROOT / "selfhost/restore-continuity.version",
}
FRESH_SCHEMA_PATH = ROOT / "chronicle-server/src/main/resources/db/migration/V1__fresh_schema.sql"
# V11's collection rewrite functions. A rollback restore compares a checkpoint taken after V11 with a backup from
# before it, whose schema has none of them, so restore-checkpoint-verify.sql carries session-local copies.
COLLECTION_REWRITE_MIGRATION = ROOT / "chronicle-server/src/main/resources/db/migration/V11__per_platform_collection_sources.sql"
COLLECTION_REWRITE_FUNCTION = re.compile(r"^CREATE FUNCTION public\.(chronicle_collection_\w+_v3)\(.*?^\$\$;$", re.S | re.M)
RESTORE_RECEIPT_VERSION_PREFIX = "    CONSTRAINT restore_continuity_reconciliations_contract_version_check CHECK ((contract_version = "
OUTPUTS = {
    ROOT / "docs" / "generated" / "chronicle-contracts.md": "markdown",
    ROOT / "chronicle-web" / "src" / "modern" / "generated" / "chronicle-contracts.ts": "typescript",
    ROOT / "deploy" / "cue" / "chronicle_contracts.gen.cue": "cue",
    ROOT / "generated" / "domain-contracts" / "chronicle-domain-contracts.json": "domain-json",
}
UPLOAD_LIMIT_FIELD = "MAX_REQUEST_SIZE_BYTES"
UPLOAD_HEADROOM_FIELD = "REQUEST_HEADER_HEADROOM_BYTES"
UPLOAD_LIMIT_ADAPTERS = {
    ROOT / "selfhost/caddy/snippets.caddy": (
        "\timport chronicle_body_limit {limit}\n", "        read_body {body_timeout}s\n"),
    ROOT / "selfhost/chronicle": (
        "LB_MIN_BODY_BYTES={limit}\n", "LB_MIN_HEADER_BYTES={header_headroom}\n",
        "LB_MIN_IDLE_SECONDS={body_timeout}\n"),
    ROOT / "selfhost/.env.example": (
        "LB_MAX_BODY_BYTES={limit}\n", "LB_IDLE_TIMEOUT_SECONDS={body_timeout}\n",
        "LB_MAX_HEADER_BYTES={header_headroom}\n"),
    ROOT / "tests/deployment/selfhost-topology.compose.yml":
        "      TOPOLOGY_BODY_LIMIT: ${{TOPOLOGY_BODY_LIMIT:-{limit}}}\n",
}
RHIZOME_TEMPLATE = ROOT / "selfhost/config/rhizome.yaml.template"
JETTY_TEMPLATE = ROOT / "selfhost/config/jetty.yaml.template"
INPUTS = (SCHEMA_PATH, RHIZOME_TEMPLATE, JETTY_TEMPLATE, OPENAPI_PATH, FORM_WINDOW_FIXTURE, PAYLOAD_FIXTURE_REGISTRY, WEB_DAY_FIXTURE, STRING_LENGTH_CASES, *WEB_BACKEND_GOLDENS,
          *RESTORE_CHECKPOINT_TEMPLATES, *RESTORE_CHECKPOINT_PARTS.values(), *UPLOAD_LIMIT_ADAPTERS, FRESH_SCHEMA_PATH,
          COLLECTION_REWRITE_MIGRATION, STORAGE_RECORD_VALUES, PROBLEM_TYPES, STORAGE_GRAPH_TEMPLATE,
          ROOT / "scripts/storage_graph.py", ROOT / "scripts/storage_dependencies.py",
          ROOT / "scripts/mobile_storage_dependencies.py", ROOT / "scripts/local_storage_dependencies.py")


TS_EXPORT_NAMES = {
    "AndroidUploadIssueCode": "ANDROID_UPLOAD_ISSUE_CODES",
    "ApiKeyScope": "API_KEY_SCOPES",
    "ParticipantFormKind": "PARTICIPANT_FORM_KINDS",
    "UploadType": "UPLOAD_TYPES",
    "BrowserErrorKind": "BROWSER_ERROR_KINDS",
    "StudySettingType": "STUDY_SETTING_TYPES",
    "AppUsageFrequency": "APP_USAGE_FREQUENCIES",
    "AppUsageDayState": "APP_USAGE_DAY_STATES",
    "AppUsageDayConflict": "APP_USAGE_DAY_CONFLICTS",
    "DeploymentProfile": "DEPLOYMENT_PROFILES",
    "ObservabilityBackend": "OBSERVABILITY_BACKENDS",
    "SourceDeviceType": "SOURCE_DEVICE_TYPES",
    "ParticipantDataType": "PARTICIPANT_DATA_TYPES",
    "ParticipationStatus": "PARTICIPATION_STATUSES",
    "StudyLifecycleStatus": "STUDY_LIFECYCLE_STATUSES",
    "ConsentTrigger": "CONSENT_TRIGGERS",
    "CollectionPrivacyClass": "COLLECTION_PRIVACY_CLASSES",
    "WithdrawalMode": "WITHDRAWAL_MODE_VALUES",
    "CollectionPlatform": "COLLECTION_PLATFORMS",
    "AndroidFlavour": "ANDROID_FLAVOURS",
    "IosBuild": "IOS_BUILDS",
    "CollectionSourceOption": "COLLECTION_SOURCE_OPTIONS",
    "IosHealthKitQuantityType": "IOS_HEALTHKIT_QUANTITY_TYPES",
    "HealthConnectRecordType": "HEALTH_CONNECT_RECORD_TYPES",
    "AndroidCollectionSource": "ANDROID_COLLECTION_SOURCES",
    "IosCollectionSource": "IOS_COLLECTION_SOURCES",
    "AndroidSensorType": "ANDROID_SENSOR_TYPES",
    "StudyFeature": "STUDY_FEATURES",
    "CollectionPreset": "COLLECTION_PRESETS",
    "SharedDeviceUseAnswer": "SHARED_DEVICE_USE_ANSWER_KEYS",
    "DeviceSharingStatus": "DEVICE_SHARING_STATUS_KEYS",
}
# Enums whose values cross the wire as a different string (annotation wireValue): rendered as key-to-value objects.
WIRE_VALUE_ENUMS = {"SharedDeviceUseAnswer": "SHARED_DEVICE_USE_ANSWER", "DeviceSharingStatus": "DEVICE_SHARING_STATUS"}


def upload_limit_bytes(schema: dict) -> int:
    limit = schema["constants"][UPLOAD_LIMIT_FIELD]["value"]
    if type(limit) is not int or not 0 < limit <= 2**31 - 1:
        raise ValueError("The upload limit must be a positive Kotlin Int-sized byte count")
    headroom = schema["constants"][UPLOAD_HEADROOM_FIELD]["value"]
    if type(headroom) is not int or not 0 < headroom < limit:
        raise ValueError("Upload header headroom must be positive and smaller than the body limit")
    return limit


def problem_type(code: str) -> str:
    uri = json.loads(PROBLEM_TYPES.read_text())[code]
    if not re.fullmatch(r"tag:[a-z0-9.-]+,[0-9]{4}:" + re.escape(code), uri):
        raise ValueError(f"Expected a {code} tag URI")
    return uri


def render_kotlin_constants(schema: dict) -> str:
    return "\n".join(generated_header("//") + [
        "", "package com.openlattice.chronicle.generated", "",
        "public object UploadLimits {",
        f"    public const val {UPLOAD_LIMIT_FIELD}: Long = {upload_limit_bytes(schema)}L",
        f"    public const val {UPLOAD_HEADROOM_FIELD}: Int = {schema['constants'][UPLOAD_HEADROOM_FIELD]['value']}",
        *(f"    public const val {code}_TYPE: String = {json.dumps(problem_type(code))}"
          for code in sorted(json.loads(PROBLEM_TYPES.read_text()))),
        f"    public const val UPLOAD_ROW_REJECTED_CODE: String = \"{schema['constants']['UPLOAD_ROW_REJECTED_CODE']['value']}\"",
        f"    public const val SERVER_UPDATE_REQUIRED_CODE: String = \"{schema['constants']['SERVER_UPDATE_REQUIRED_CODE']['value']}\"",
        "}", "",
    ])


def enrollment_locked_fields(schema: dict) -> dict[str, str]:
    fields = {}
    for name, body in enum_value_bodies(schema, "StudySettingType"):
        if annotation(body, "lockedAfterEnrollment") is None or not annotation_bool(body, "lockedAfterEnrollment"):
            continue
        field = annotation(body, "formField")
        if not field:
            raise ValueError(f"Enrollment-locked setting {name} needs its form field")
        fields[name] = field
    return fields


def synchronous_export_limits(schema: dict) -> dict[str, int]:
    limits = {name: body["value"] for name, body in schema["constants"].items() if name.startswith("SYNC_EXPORT_")}
    if any(type(value) is not int or not 0 < value <= 2**31 - 1 for value in limits.values()):
        raise ValueError("Synchronous export limits must be positive Kotlin Int values")
    return limits


def browser_download_fields(schema: dict) -> dict[str, str]:
    fields = {name: body["value"] for name, body in schema["constants"].items() if name.startswith("BROWSER_DOWNLOAD_")}
    if any(not isinstance(value, str) or not value for value in fields.values()):
        raise ValueError("Browser download fields must be nonempty strings")
    return fields


COLLECTION_DEFAULT_INTS = ("COLLECTION_DEFAULT_SENSOR_RATE_HZ", "COLLECTION_DEFAULT_SENSOR_DUTY_ACTIVE_SECONDS",
                           "COLLECTION_DEFAULT_SENSOR_DUTY_PERIOD_SECONDS", "COLLECTION_DEFAULT_INTERVAL_SECONDS",
                           "COLLECTION_DEFAULT_IOS_PEDOMETER_BIN_SECONDS", "COLLECTION_DEFAULT_IOS_SOUND_WINDOW_SECONDS",
                           "COLLECTION_DEFAULT_IOS_SOUND_PERIOD_SECONDS",
                           "COLLECTION_DEFAULT_IOS_USER_IDENTIFICATION_THRESHOLD_MINUTES")
# OpenAPI (schema, property) whose `default` each constant owns.
COLLECTION_DEFAULT_SPEC_FIELDS = {
    "COLLECTION_DEFAULT_SENSOR_RATE_HZ": ("AndroidSensorSetting", "samplingRateHz"),
    "COLLECTION_DEFAULT_SENSOR_DUTY_ACTIVE_SECONDS": ("AndroidSensorSetting", "dutyCycleActiveSeconds"),
    "COLLECTION_DEFAULT_SENSOR_DUTY_PERIOD_SECONDS": ("AndroidSensorSetting", "dutyCyclePeriodSeconds"),
    "COLLECTION_DEFAULT_IOS_PEDOMETER_BIN_SECONDS": ("IosPedometerPolicy", "binSeconds"),
    "COLLECTION_DEFAULT_IOS_SOUND_WINDOW_SECONDS": ("IosSoundClassificationPolicy", "windowSeconds"),
    "COLLECTION_DEFAULT_IOS_SOUND_PERIOD_SECONDS": ("IosSoundClassificationPolicy", "periodSeconds"),
    "COLLECTION_DEFAULT_IOS_USER_IDENTIFICATION_THRESHOLD_MINUTES": ("IosUserIdentificationPolicy", "thresholdMinutes"),
    "COLLECTION_DEFAULT_IOS_KEEP_RUNNING_WITH_LOCATION": ("IosSourceSetting", "keepRunningWithLocation"),
}
COLLECTION_DEFAULT_BOOLS = ("COLLECTION_DEFAULT_IOS_KEEP_RUNNING_WITH_LOCATION",)


def collection_defaults(schema: dict) -> dict[str, Any]:
    """The defaults a study inherits when it names none; one owner for Kotlin, the web and the spec."""
    values = {name: schema["constants"][name]["value"] for name in
              (*COLLECTION_DEFAULT_INTS, *COLLECTION_DEFAULT_BOOLS, "STUDY_DEFAULT_WITHDRAWAL_MODE")}
    if any(type(values[name]) is not int or values[name] <= 0 for name in COLLECTION_DEFAULT_INTS):
        raise ValueError("Collection defaults must be positive integers")
    if any(type(values[name]) is not bool for name in COLLECTION_DEFAULT_BOOLS):
        raise ValueError(f"{COLLECTION_DEFAULT_BOOLS} must be booleans")
    if values["STUDY_DEFAULT_WITHDRAWAL_MODE"] not in dict(enum_values(schema, "WithdrawalMode")):
        raise ValueError("STUDY_DEFAULT_WITHDRAWAL_MODE must be a WithdrawalMode")
    spec = yaml.safe_load(OPENAPI_PATH.read_text(encoding="utf-8"))["components"]["schemas"]
    for name, (component, field) in COLLECTION_DEFAULT_SPEC_FIELDS.items():
        if spec[component]["properties"][field].get("default") != values[name]:
            raise ValueError(f"OpenAPI {component}.{field} default must match {name}")
    return values


def collection_default_outputs(schema: dict) -> dict[Path, str]:
    values = collection_defaults(schema)
    lines = generated_header("//") + ["", "package com.openlattice.chronicle.generated", "",
        "import com.openlattice.chronicle.study.WithdrawalMode", "",
        "public object CollectionDefaultValues {",
        f"    public const val SENSOR_RATE_HZ: Int = {values['COLLECTION_DEFAULT_SENSOR_RATE_HZ']}",
        f"    public const val SENSOR_DUTY_ACTIVE_SECONDS: Int = {values['COLLECTION_DEFAULT_SENSOR_DUTY_ACTIVE_SECONDS']}",
        f"    public const val SENSOR_DUTY_PERIOD_SECONDS: Int = {values['COLLECTION_DEFAULT_SENSOR_DUTY_PERIOD_SECONDS']}",
        f"    public const val INTERVAL_SECONDS: Long = {values['COLLECTION_DEFAULT_INTERVAL_SECONDS']}L",
        f"    public const val IOS_PEDOMETER_BIN_SECONDS: Int = {values['COLLECTION_DEFAULT_IOS_PEDOMETER_BIN_SECONDS']}",
        f"    public const val IOS_SOUND_WINDOW_SECONDS: Int = {values['COLLECTION_DEFAULT_IOS_SOUND_WINDOW_SECONDS']}",
        f"    public const val IOS_SOUND_PERIOD_SECONDS: Int = {values['COLLECTION_DEFAULT_IOS_SOUND_PERIOD_SECONDS']}",
        f"    public const val IOS_USER_IDENTIFICATION_THRESHOLD_MINUTES: Int = "
        f"{values['COLLECTION_DEFAULT_IOS_USER_IDENTIFICATION_THRESHOLD_MINUTES']}",
        f"    public const val IOS_KEEP_RUNNING_WITH_LOCATION: Boolean = "
        f"{str(values['COLLECTION_DEFAULT_IOS_KEEP_RUNNING_WITH_LOCATION']).lower()}",
        f"    public val WITHDRAWAL_MODE: WithdrawalMode = WithdrawalMode.{values['STUDY_DEFAULT_WITHDRAWAL_MODE']}",
        "}", ""]
    return {ROOT / "chronicle-models/src/main/kotlin/com/openlattice/chronicle/generated/CollectionDefaultValues.kt": "\n".join(lines)}


def header_fields(schema: dict) -> dict[str, str]:
    fields = {name: body["value"] for name, body in schema["constants"].items()
              if name.endswith(("_HEADER", "_HEADER_VALUE"))}
    if any(not isinstance(value, str) or not value for value in fields.values()):
        raise ValueError("Header names and values must be nonempty strings")
    return fields


def researcher_transitions(schema: dict, *, include_api_only: bool) -> dict[str, list[str]]:
    rows = dict(enum_value_bodies(schema, "ParticipationStatus"))
    table = {}
    for status, body in rows.items():
        visible = annotation(body, "researcherTargets")
        extra = annotation(body, "researcherApiOnlyTargets")
        if visible is None or extra is None:
            raise ValueError(f"Missing researcher transitions for {status}")
        targets = visible.split(",") if visible else []
        combined = targets + (extra.split(",") if extra else [])
        if len(set(combined)) != len(combined) or status in combined or set(combined) - rows.keys():
            raise ValueError(f"Invalid researcher transitions for {status}")
        for blocked in ("UNKNOWN", "ERASED"):
            if (status == blocked and combined) or blocked in combined:
                raise ValueError(f"Researcher transitions cannot involve {blocked}")
        table[status] = combined if include_api_only else targets
    return table


def researcher_enrollment_contract(schema: dict) -> str:
    lines = generated_header("//") + ["", "package com.openlattice.chronicle.generated", "",
        "import com.openlattice.chronicle.data.ParticipationStatus", "",
        "internal object ResearcherEnrollmentContracts {",
        f"    const val PARTICIPANT_WITHDRAWN_CODE: String = {kotlin_string(schema['constants']['PARTICIPANT_WITHDRAWN_CODE']['value'])}",
        "    val transitions: Map<String, Set<ParticipationStatus>> = mapOf("]
    for status, targets in researcher_transitions(schema, include_api_only=True).items():
        if targets:
            lines.append(f"        ParticipationStatus.{status}.name to setOf(")
            lines.extend(f"            ParticipationStatus.{target}," for target in targets)
            lines.append("        ),")
    return "\n".join(lines + ["    )", "}", ""])


def web_policy_outputs(schema: dict) -> dict[Path, str]:
    values = schema["constants"]
    api = yaml.safe_load(OPENAPI_PATH.read_text(encoding="utf-8"))
    lines = generated_header("//") + ["", "package com.openlattice.chronicle.generated", "", "public object SynchronousExportBounds {"]
    for name in synchronous_export_limits(schema):
        lines.append(f"    public const val {name}: Int = {values[name]['value']}")
    lines += ["}", ""]
    browser = generated_header("//") + ["", "package com.openlattice.chronicle.generated", "", "public object BrowserDownloadContracts {"]
    browser += [f"    public const val {name}: String = {json.dumps(value)}" for name, value in browser_download_fields(schema).items()]
    browser += ["}", ""]
    error_path = values["BROWSER_ERROR_REPORT_PATH"]["value"]
    report = api["paths"][error_path]["post"]["requestBody"]["content"]["application/json"]["schema"]
    if report["properties"]["kind"]["enum"] != [value for value, _ in enum_values(schema, "BrowserErrorKind")]:
        raise ValueError("Browser error kinds must match their LinkML owner")
    errors = generated_header("//") + ["", "package com.openlattice.chronicle.generated", "",
        "public object BrowserErrorContracts {",
        f"    public const val BROWSER_ERROR_REPORT_PATH: String = {json.dumps(error_path)}", "}", ""]
    processing = generated_header("//") + ["", "package com.openlattice.chronicle.generated", "",
        "public object ParticipantProcessingContracts {",
        f"    public const val PARTICIPANT_PROCESSING_BLOCKED_CODE: String = {json.dumps(values['PARTICIPANT_PROCESSING_BLOCKED_CODE']['value'])}",
        f"    public const val PARTICIPANT_ID_PATTERN: String = {json.dumps(values['PARTICIPANT_ID_PATTERN']['value'])}",
        f"    public const val PARTICIPANT_ALREADY_REGISTERED_CODE: String = {json.dumps(values['PARTICIPANT_ALREADY_REGISTERED_CODE']['value'])}",
        f"    public const val PARTICIPANT_SUBMISSION_CONFLICT_CODE: String = {json.dumps(values['PARTICIPANT_SUBMISSION_CONFLICT_CODE']['value'])}", "}", ""]
    return {ROOT / "chronicle-server/src/main/kotlin/com/openlattice/chronicle/generated/ResearcherEnrollmentContracts.kt":
                researcher_enrollment_contract(schema),
            ROOT / "chronicle-models/src/main/kotlin/com/openlattice/chronicle/generated/SynchronousExportBounds.kt": "\n".join(lines),
            ROOT / "chronicle-models/src/main/kotlin/com/openlattice/chronicle/generated/BrowserDownloadContracts.kt": "\n".join(browser),
            ROOT / "chronicle-models/src/main/kotlin/com/openlattice/chronicle/generated/BrowserErrorContracts.kt": "\n".join(errors),
            ROOT / "chronicle-models/src/main/kotlin/com/openlattice/chronicle/generated/ParticipantProcessingContracts.kt": "\n".join(processing)}


def study_enum_outputs(schema: dict) -> dict[Path, str]:
    api = yaml.safe_load(OPENAPI_PATH.read_text(encoding="utf-8"))
    if api["components"]["schemas"]["WithdrawalMode"]["enum"] != [value for value, _ in enum_values(schema, "WithdrawalMode")]:
        raise ValueError("OpenAPI WithdrawalMode must match its LinkML owner")
    api_frequency = api["components"]["schemas"]["AppUsageFrequency"]["enum"]
    if api_frequency != [value for value, _ in enum_values(schema, "AppUsageFrequency")]:
        raise ValueError("OpenAPI AppUsageFrequency must match its LinkML owner")
    if api["components"]["schemas"]["AppUsageDayState"]["enum"] != [value for value, _ in enum_values(schema, "AppUsageDayState")]:
        raise ValueError("OpenAPI AppUsageDayState must match its LinkML owner")
    api_issue_codes = api["components"]["schemas"]["AndroidUploadDiagnosticEvent"]["properties"]["issueCode"]["x-extensible-enum"]
    if api_issue_codes != [value for value, _ in enum_values(schema, "AndroidUploadIssueCode")]:
        raise ValueError("OpenAPI AndroidUploadDiagnosticEvent.issueCode must match its LinkML owner")
    outputs = {}
    for name, package in (("StudySettingType", "study"), ("AppUsageFrequency", "settings"), ("BrowserErrorKind", "observability"),
                          ("AndroidUploadIssueCode", "collection"), ("WithdrawalMode", "study"),
                          ("AppUsageDayState", "survey"), ("AppUsageDayConflict", "survey")):
        parameter = {"StudySettingType": "(\n    public val lockedAfterEnrollment: Boolean,\n"
                                         "    /** The setting keys fixed at the first enrollment; empty fixes the whole setting. */\n"
                                         "    public val lockedFields: Set<String> = emptySet(),\n)",
                     "AndroidUploadIssueCode": "(public val category: String)"}.get(name, "")
        lines = generated_header("//") + ["", f"package com.openlattice.chronicle.{package}", "",
            f"public enum class {name}{parameter} {{"]
        for value, body in enum_value_bodies(schema, name):
            locked_keys = annotation_value(body, "lockedFields") or []
            argument = ((f"({str(value in enrollment_locked_fields(schema)).lower()}"
                         + (", setOf(" + ", ".join(kotlin_string(key) for key in locked_keys) + ")" if locked_keys else "")
                         + ")") if name == "StudySettingType"
                        else f"({kotlin_string(annotation(body, 'category'))})" if name == "AndroidUploadIssueCode" else "")
            lines.append(f"    {value}{argument},")
        lines.extend(["}", ""])
        outputs[ROOT / f"chronicle-models/src/main/kotlin/com/openlattice/chronicle/{package}/{name}.kt"] = "\n".join(lines)
    for name, target in (
        ("ApiKeyScope", "chronicle-api/src/main/kotlin/com/openlattice/chronicle/apikey/ApiKeyScope.kt"),
        ("UploadType", "chronicle-server/src/main/kotlin/com/openlattice/chronicle/services/upload/UploadType.kt"),
        ("ParticipantFormKind", "chronicle-models/src/main/kotlin/com/openlattice/chronicle/participantaccess/ParticipantFormKind.kt"),
    ):
        package = target.split("/com/openlattice/chronicle/", 1)[1].rsplit("/", 1)[0].replace("/", ".")
        parameters = "(public val countsAsResearchReceipt: Boolean)" if name == "UploadType" else ""
        lines = generated_header("//") + ["", f"package com.openlattice.chronicle.{package}", "",
            f"public enum class {name}{parameters} {{"]
        lines += [f"    {value}" + (f"({str(annotation_bool(body, 'countsAsResearchReceipt')).lower()})" if name == "UploadType" else "") + ","
                  for value, body in enum_value_bodies(schema, name)]
        if name == "ParticipantFormKind":
            lines[-1] = lines[-1].removesuffix(",") + ";"
            lines += ["", "    public val requiresSubmissionDate: Boolean",
                "        get() = this == TIME_USE_DIARY || this == QUESTIONNAIRE", "",
                "    public fun dailySubmissionResourceKey(date: java.time.LocalDate): String {",
                '        require(this == TIME_USE_DIARY) { "This form has no daily submission resource" }',
                '        return "time-use-diary:$date"', "    }"]
        lines += ["}", ""]
        outputs[ROOT / target] = "\n".join(lines)
    return outputs


def upload_limit_outputs(schema: dict) -> dict[Path, str]:
    limit = upload_limit_bytes(schema)
    outputs = {ROOT / "chronicle-models/src/main/kotlin/com/openlattice/chronicle/generated/UploadLimits.kt":
               render_kotlin_constants(schema),
               ROOT / "generated/upload-limits.json": json.dumps({name: schema['constants'][name]['value']
                   for name in (UPLOAD_LIMIT_FIELD, UPLOAD_HEADROOM_FIELD)}, indent=2) + "\n"}
    for path, templates in UPLOAD_LIMIT_ADAPTERS.items():
        lines = path.read_text().splitlines(keepends=True)
        for template in (templates,) if isinstance(templates, str) else templates:
            prefix = template.partition("{")[0]
            if sum(line.startswith(prefix) for line in lines) != 1:
                raise ValueError(f"Expected one upload-limit adapter in {path}: {prefix}")
            generated = template.format(limit=limit, body_timeout=schema["constants"]["UPLOAD_BODY_TIMEOUT_SECONDS"]["value"],
                                        header_headroom=schema["constants"][UPLOAD_HEADROOM_FIELD]["value"])
            lines = [generated if line.startswith(prefix) else line for line in lines]
        outputs[path] = "".join(lines)
    return outputs


def load_schema() -> dict:
    return yaml.safe_load(SCHEMA_PATH.read_text(encoding="utf-8"))


def source_sha256() -> str:
    return hashlib.sha256(SCHEMA_PATH.read_bytes()).hexdigest()


def generated_header(comment_prefix: str, source: Path = SCHEMA_PATH) -> list[str]:
    return [
        f"{comment_prefix} Generated by scripts/generate-chronicle-contracts.py from {source.relative_to(ROOT)}.",
        f"{comment_prefix} Source-SHA256: {hashlib.sha256(source.read_bytes()).hexdigest()}",
        f"{comment_prefix} Do not edit by hand.",
    ]


def enum_values(schema: dict, enum_name: str) -> list[tuple[str, str]]:
    values = schema["enums"][enum_name]["permissible_values"]
    out = []
    for value, body in values.items():
        description = ""
        if isinstance(body, dict):
            description = str(body.get("description") or "")
        out.append((str(value), description))
    return out


def enum_value_bodies(schema: dict, enum_name: str) -> list[tuple[str, dict[str, Any]]]:
    values = schema["enums"][enum_name]["permissible_values"]
    out = []
    for value, body in values.items():
        out.append((str(value), body if isinstance(body, dict) else {}))
    return out


def annotation(body: dict[str, Any], key: str) -> str | None:
    raw = (body.get("annotations") or {}).get(key)
    if isinstance(raw, dict):
        value = raw.get("value")
    else:
        value = raw
    if value is None:
        return None
    return str(value)


def annotation_bool(body: dict[str, Any], key: str) -> bool:
    value = annotation(body, key)
    if value is None:
        raise ValueError(f"Missing boolean annotation {key}")
    if value.lower() == "true":
        return True
    if value.lower() == "false":
        return False
    raise ValueError(f"Invalid boolean annotation {key}: {value}")


def annotation_int(body: dict[str, Any], key: str) -> int | None:
    value = annotation(body, key)
    return None if value is None else int(value)


def ts_string(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def kotlin_string(value: str) -> str:
    if "$" in value:
        raise ValueError(f"Kotlin string templates are not generated: {value}")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def cue_string(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def lower_camel_from_upper_snake(value: str) -> str:
    parts = value.lower().split("_")
    return parts[0] + "".join(part.capitalize() for part in parts[1:])


def render_typescript_enums(schema: dict) -> list[str]:
    lines = []
    for enum_name, export_name in TS_EXPORT_NAMES.items():
        values = [value for value, _ in enum_values(schema, enum_name)]
        single_line = f"export const {export_name} = [{', '.join(ts_string(value) for value in values)}] as const;"
        if len(single_line) <= 120:
            lines.append(single_line)
        else:
            lines.append(f"export const {export_name} = [")
            for value in values:
                lines.append(f"  {ts_string(value)},")
            lines.append("] as const;")
        lines.append(f"export type {enum_name} = (typeof {export_name})[number];")
        lines.append("")
        object_name = {"ParticipationStatus": "PARTICIPATION_STATUS", "StudyLifecycleStatus": "STUDY_LIFECYCLE_STATUS",
                       "BrowserErrorKind": "BROWSER_ERROR_KIND", "WithdrawalMode": "WITHDRAWAL_MODE"}.get(enum_name)
        if object_name:
            lines += [f"export const {object_name} = {{", *[f"  {value}: {ts_string(value)}," for value in values], "} as const;", ""]

    return lines


SOURCE_CONTRACT_FIELDS = (
    ("id", "string"), ("enumName", "string"), ("platform", "CollectionPlatform"), ("description", "string"),
    ("api", "string"), ("uploadPath", "string | null"), ("requestSchema", "string | null"), ("table", "string | null"),
    ("rows", "string | null"), ("exportType", "ParticipantDataType | null"), ("privacyClass", "CollectionPrivacyClass"),
    ("consentGated", "boolean"), ("defaultEnabled", "boolean"), ("intervalGated", "boolean"), ("active", "boolean"),
    ("deviceDependent", "boolean"), ("permission", "string"), ("options", "readonly CollectionSourceOption[]"),
    ("label", "string | null"), ("labelEs", "string | null"), ("descriptionEs", "string | null"),
    ("presets", "readonly CollectionPreset[]"),
)
PLATFORM_TS = {"android": ("Android", "ANDROID", "flavours", "AndroidFlavour"), "ios": ("Ios", "IOS", "builds", "IosBuild")}


def ts_value(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, int):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(ts_value(item) for item in value) + "]"
    return ts_string(str(value))


def render_typescript_sources(contract: dict) -> list[str]:
    # The fields every platform's source carries are declared once; each platform adds its own.
    lines = ["export type CollectionSourceContract<Source extends string> = {"]
    for field, type_name in SOURCE_CONTRACT_FIELDS:
        lines.append(f"  readonly {field}: {'Source' if field == 'id' else type_name};")
    lines += ["};", ""]
    for platform, (prefix, upper, membership, membership_type) in PLATFORM_TS.items():
        sources = contract[f"{platform}CollectionSources"]
        lines.append(f"export const {upper}_COLLECTION_SOURCE = {{")
        lines.extend(f"  {source['enumName']}: {ts_string(source['id'])}," for source in sources)
        lines.extend([f"}} as const satisfies Record<string, {prefix}CollectionSource>;", ""])
        lines.append(f"export type {prefix}CollectionSourceContract = CollectionSourceContract<{prefix}CollectionSource> & {{")
        lines.append(f"  readonly {membership}: readonly {membership_type}[];")
        if platform == "android":
            lines += ["  readonly androidSensorType: AndroidSensorType | null;", "  readonly sensorDisplayOrder: number | null;",
                      "  readonly sensorSampling: 'continuous' | 'onChange' | null;"]
        lines += ["};", "", f"export const {upper}_COLLECTION_SOURCE_CONTRACTS = ["]
        for source in sources:
            lines.append("  {")
            for field, _ in SOURCE_CONTRACT_FIELDS:
                lines.append(f"    {field}: {ts_value(source[field])},")
            lines.append(f"    {membership}: {ts_value(source[membership])},")
            if platform == "android":
                lines.append(f"    androidSensorType: {ts_value(source['androidSensorType'])},")
                lines.append(f"    sensorDisplayOrder: {ts_value(source['sensorDisplayOrder'])},")
                lines.append(f"    sensorSampling: {ts_value(source['sensorSampling'])},")
            lines.append("  },")
        lines.extend([f"] as const satisfies readonly {prefix}CollectionSourceContract[];", ""])
    return lines


def render_typescript_sensors(contract: dict) -> list[str]:
    lines = [
        "export type AndroidSensorMapping = {",
        "  readonly androidSensorType: AndroidSensorType;",
        "  readonly collectionSource: AndroidCollectionSource;",
        "  readonly collectionSourceEnum: string;",
        "  readonly active: boolean;",
        "  readonly displayOrder: number;",
        "};",
        "",
        "export const ANDROID_SENSOR_MAPPINGS = [",
    ]
    for mapping in contract["androidSensorMappings"]:
        lines.extend([
            "  {",
            f"    androidSensorType: {ts_string(mapping['androidSensorType'])},",
            f"    collectionSource: {ts_string(mapping['collectionSource'])},",
            f"    collectionSourceEnum: {ts_string(mapping['collectionSourceEnum'])},",
            f"    active: {str(mapping['active']).lower()},",
            f"    displayOrder: {mapping['displayOrder']},",
            "  },",
        ])
    lines.extend(["] as const satisfies readonly AndroidSensorMapping[];", ""])
    return lines


SOURCE_SUBSETS = (("active", "Active"), ("consentGated", "ConsentGated"), ("defaultEnabled", "DefaultEnabled"),
                  ("intervalGated", "IntervalGated"), ("deviceDependent", "DeviceDependent"))


def render_typescript_subsets(contract: dict) -> list[str]:
    lines = []
    for platform, (prefix, upper, membership, membership_type) in PLATFORM_TS.items():
        for key, label in SOURCE_SUBSETS:
            snake = re.sub(r"(?<!^)(?=[A-Z])", "_", label).upper()
            export_name = f"{snake}_{upper}_COLLECTION_SOURCES"
            lines.append(f"export const {export_name} = [")
            lines.extend(f"  {ts_string(value)}," for value in contract[f"{key}{prefix}CollectionSources"])
            lines += ["] as const;", f"export type {label}{prefix}CollectionSource = (typeof {export_name})[number];", ""]
        groups = contract[f"{platform}{membership.capitalize()}Sources"]
        lines.append(f"export const {upper}_{membership.upper()}_SOURCES = {{")
        for group, values in groups.items():
            lines.append(f"  {group}: [{', '.join(ts_string(value) for value in values)}],")
        lines += [f"}} as const satisfies Record<{membership_type}, readonly {prefix}CollectionSource[]>;", ""]
    options = contract["collectionSourceOptions"]
    lines.append("export const COLLECTION_SOURCE_OPTION_PLATFORMS = {")
    lines.extend(f"  {option}: {ts_string(platform)}," for option, platform in options.items())
    lines += ["} as const satisfies Record<CollectionSourceOption, CollectionPlatform>;", ""]
    return lines


def render_typescript(schema: dict) -> str:
    contract = domain_contract(schema)["contracts"]
    lines = ["", f"export const {UPLOAD_LIMIT_FIELD} = {upload_limit_bytes(schema)} as const;", "",
             *render_typescript_enums(schema), *render_typescript_sources(contract),
             *render_typescript_sensors(contract), *render_typescript_subsets(contract)]
    lines.append("export const RESEARCHER_ENROLLMENT_TRANSITIONS = {")
    for status, targets in researcher_transitions(schema, include_api_only=False).items():
        lines.append(f"  {status}: {ts_value(targets)},")
    lines.append("} as const satisfies Record<ParticipationStatus, readonly ParticipationStatus[]>;")
    lines.append(f"export const PARTICIPANT_WITHDRAWN_CODE = {ts_string(schema['constants']['PARTICIPANT_WITHDRAWN_CODE']['value'])} as const;")
    for name in synchronous_export_limits(schema):
        lines.append(f"export const {name} = {schema['constants'][name]['value']} as const;")
    lines.extend(f"export const {name} = {ts_string(value)} as const;" for name, value in browser_download_fields(schema).items())
    lines.append(f"export const BROWSER_ERROR_REPORT_PATH = {ts_string(schema['constants']['BROWSER_ERROR_REPORT_PATH']['value'])} as const;")
    lines.append(f"export const PARTICIPANT_PROCESSING_BLOCKED_CODE = {ts_string(schema['constants']['PARTICIPANT_PROCESSING_BLOCKED_CODE']['value'])} as const;")
    lines.append(f"export const PARTICIPANT_ID_PATTERN = {ts_string(schema['constants']['PARTICIPANT_ID_PATTERN']['value'])} as const;")
    lines.append(f"export const PARTICIPANT_ALREADY_REGISTERED_CODE = {ts_string(schema['constants']['PARTICIPANT_ALREADY_REGISTERED_CODE']['value'])} as const;")
    lines.append(f"export const PARTICIPANT_SUBMISSION_CONFLICT_CODE = {ts_string(schema['constants']['PARTICIPANT_SUBMISSION_CONFLICT_CODE']['value'])} as const;")
    lines.append(f"export const PARTICIPANT_LIMIT_REACHED_CODE = {ts_string(schema['constants']['PARTICIPANT_LIMIT_REACHED_CODE']['value'])} as const;")
    for name in header_fields(schema):
        lines.append(f"export const {name} = {ts_string(schema['constants'][name]['value'])} as const;")
    categories = {code: annotation(body, "category") for code, body in enum_value_bodies(schema, "AndroidUploadIssueCode")}
    if not all(categories.values()):
        raise ValueError("Every AndroidUploadIssueCode needs a category annotation")
    lines.append("export const ANDROID_UPLOAD_ISSUE_CATEGORIES = {")
    lines += [f"  {code}: {ts_string(category)}," for code, category in categories.items()]
    lines.append("} as const;")
    for name, value in collection_defaults(schema).items():
        rendered = str(value).lower() if type(value) is bool else value if type(value) is int else ts_string(value)
        lines.append(f"export const {name} = {rendered} as const;")
    lines.append(f"export const SESSION_IDLE_WINDOW_MS_FIELD = {ts_string(schema['constants']['SESSION_IDLE_WINDOW_MS_FIELD']['value'])} as const;")
    for enum_name, object_name in WIRE_VALUE_ENUMS.items():
        lines.append(f"export const {object_name} = {{")
        lines += [f"  {key}: {ts_string(annotation(body, 'wireValue'))}," for key, body in enum_value_bodies(schema, enum_name)]
        lines.append("} as const;")
        lines.append(f"export type {enum_name}Value = (typeof {object_name})[keyof typeof {object_name}];")
    lines.append("export const SHARED_DEVICE_USE_ANSWER_LABELS_ES = {")
    lines += [f"  {key}: {ts_string(annotation(body, 'labelEs'))},"
              for key, body in enum_value_bodies(schema, "SharedDeviceUseAnswer")]
    lines.append("} as const;")
    lines.append("export const ENROLLMENT_LOCKED_SETTING_KEYS = {")
    lines += [f"  {name}: {ts_value(annotation_value(body, 'lockedFields') or [])},"
              for name, body in enum_value_bodies(schema, "StudySettingType") if name in enrollment_locked_fields(schema)]
    lines.append("} as const;")
    locked_fields = enrollment_locked_fields(schema)
    lines += ["export const ENROLLMENT_LOCKED_SETTING_FIELDS = {",
              *[f"  {name}: {ts_string(value)}," for name, value in locked_fields.items()], "} as const;", ""]
    # body starts with the blank separator line ("" head of `lines`), and is the
    # exact byte range chronicle-web's checker hashes: everything after the
    # "// Do not edit by hand.\n" line.
    body = "\n".join(lines)
    header = generated_header("//")
    header.insert(2, f"// Content-SHA256: {hashlib.sha256(body.encode('utf-8')).hexdigest()}")
    return "\n".join(header) + "\n" + body


def render_cue(schema: dict) -> str:
    lines = generated_header("//") + ["", "package chronicledeploy", ""]

    for enum_name, export_name in TS_EXPORT_NAMES.items():
        values = [value for value, _ in enum_values(schema, enum_name)]
        cue_values = " | ".join(cue_string(value) for value in values)
        cue_list_name = lower_camel_from_upper_snake(export_name)
        lines.append(f"#{enum_name}: {cue_values}")
        lines.append(f"{cue_list_name}: [")
        for value in values:
            lines.append(f"  {cue_string(value)},")
        lines.append("]")
        lines.append("")

    return "\n".join(lines)


def render_markdown(schema: dict) -> str:
    lines = [
        "# Chronicle generated contracts",
        "",
        "Generated by `scripts/generate-chronicle-contracts.py` from",
        "`ontology/chronicle.linkml.yaml`.",
        "",
        f"Source SHA-256: `{source_sha256()}`.",
        "",
        "Do not edit by hand.",
        "",
        f"Maximum request body: {upload_limit_bytes(schema)} bytes.",
        "",
    ]

    for enum_name in TS_EXPORT_NAMES:
        enum_body = schema["enums"][enum_name]
        lines.extend([
            f"## {enum_name}",
            "",
            str(enum_body.get("description") or "").strip(),
            "",
            "| Value | Description |",
            "|-------|-------------|",
        ])
        for value, description in enum_values(schema, enum_name):
            lines.append(f"| `{value}` | {description} |")
        lines.append("")

    sources = all_collection_sources(schema)
    lines += ["## Collection sources", "",
              "One platform API each. Shared Android uploads and tables name each source's part in the Rows column.", ""]
    for platform, title in (("android", "Android"), ("ios", "iOS")):
        membership, _ = SOURCE_MEMBERSHIP[platform]
        lines += [f"### {title}", "",
                  f"| Source | API | Upload path | Request schema | Table | Rows | Export type | Privacy class | Consent | "
                  f"Default | {membership.capitalize()} | Options | Permission |",
                  "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
        for source in (entry for entry in sources if entry["platform"] == platform):
            cells = [f"`{source['id']}`" + ("" if source["active"] else " (reserved)"), source["api"],
                     f"`{source['uploadPath'].split('{participantId}')[-1]}`" if source["uploadPath"] else "none",
                     source["requestSchema"] or "none", source["table"] or "none", source["rows"] or "",
                     source["exportType"] or "none", source["privacyClass"], "yes" if source["consentGated"] else "no",
                     "on" if source["defaultEnabled"] else "off", ", ".join(source[membership]) or "none",
                     ", ".join(source["options"]) or "none", source["permission"]]
            lines.append("| " + " | ".join(cell.replace("|", "\\|") for cell in cells) + " |")
        lines.append("")
    return "\n".join(lines)


def privacy_classes(schema: dict) -> list[dict[str, Any]]:
    return [
        {
            "name": value,
            "defaultEnabled": annotation_bool(body, "defaultEnabled"),
        }
        for value, body in enum_value_bodies(schema, "CollectionPrivacyClass")
    ]


def annotation_value(body: dict[str, Any], key: str) -> Any:
    raw = (body.get("annotations") or {}).get(key)
    return raw.get("value") if isinstance(raw, dict) else raw


def annotation_list(body: dict[str, Any], key: str) -> list[str]:
    value = annotation_value(body, key)
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"Annotation {key} must be a list of strings: {value!r}")
    return list(value)


# Downloads that no single collection source owns: the combined usage files, the study and participant files the
# server writes from its own records, and the hardware-sensor list.
PRODUCERS = ("combined", "server", "hardware_sensors")
SOURCE_REQUIRED = ("api", "privacyClass", "consentGated", "defaultEnabled", "intervalGated", "active", "deviceDependent",
                   "permission", "options")
SOURCE_ROW_FIELDS = ("uploadPath", "requestSchema", "table", "exportType")
SOURCE_MEMBERSHIP = {"android": ("flavours", "AndroidFlavour"), "ios": ("builds", "IosBuild")}


def source_enum_name(platform: str, identifier: str) -> str:
    return identifier.removeprefix(f"{platform}_").upper()


def collection_sources(schema: dict, platform: str) -> list[dict[str, Any]]:
    """One platform's sources from the ontology, in ontology order, with every annotation resolved."""
    membership, _ = SOURCE_MEMBERSHIP[platform]
    sources = []
    for identifier, body in enum_value_bodies(schema, COLLECTION_PLATFORMS[platform]):
        missing = [key for key in (*SOURCE_REQUIRED, membership) if annotation_value(body, key) is None]
        if missing:
            raise ValueError(f"{identifier} lacks annotations {missing}")
        produces_rows = annotation(body, "producesRows") != "false"
        source = {
            "id": identifier,
            "enumName": source_enum_name(platform, identifier),
            "platform": platform,
            "description": str(body.get("description") or ""),
            "label": annotation(body, "label"),
            "labelEs": annotation(body, "labelEs"),
            "descriptionEs": annotation(body, "descriptionEs"),
            "presets": annotation_value(body, "presets") or [],
            "api": annotation(body, "api"),
            **{field: annotation(body, field) for field in SOURCE_ROW_FIELDS},
            "rows": annotation(body, "rows"),
            "producesRows": produces_rows,
            "privacyClass": annotation(body, "privacyClass"),
            "consentGated": annotation_bool(body, "consentGated"),
            "defaultEnabled": annotation_bool(body, "defaultEnabled"),
            "intervalGated": annotation_bool(body, "intervalGated"),
            "active": annotation_bool(body, "active"),
            "deviceDependent": annotation_bool(body, "deviceDependent"),
            "permission": annotation(body, "permission"),
            "options": annotation_list(body, "options"),
            membership: annotation_list(body, membership),
        }
        if platform == "android":
            source["androidSensorType"] = annotation(body, "androidSensorType")
            source["sensorDisplayOrder"] = annotation_int(body, "sensorDisplayOrder")
            source["sensorSampling"] = annotation(body, "sensorSampling")
            source["registry"] = annotation_value(body, "registry") or {}
        sources.append(source)
    return sources


def all_collection_sources(schema: dict) -> list[dict[str, Any]]:
    sources = [source for platform in COLLECTION_PLATFORMS for source in collection_sources(schema, platform)]
    validate_collection_sources(schema, sources)
    return sources


def openapi_request_schema(operation: dict[str, Any]) -> str | None:
    body = (((operation.get("requestBody") or {}).get("content") or {}).get("application/json") or {}).get("schema") or {}
    reference = body.get("$ref") or (body.get("items") or {}).get("$ref") or ""
    return reference.removeprefix("#/components/schemas/") or None


def validate_collection_sources(schema: dict, sources: list[dict[str, Any]]) -> None:
    """Every rule the per-platform source contract promises, checked against the ontology and the OpenAPI spec."""
    problems = []
    privacy_defaults = {entry["name"]: entry["defaultEnabled"] for entry in privacy_classes(schema)}
    option_platforms = {value: annotation(body, "platform") for value, body in enum_value_bodies(schema, "CollectionSourceOption")}
    data_types = {value for value, _ in enum_values(schema, "ParticipantDataType")}
    sensor_types = [value for value, _ in enum_values(schema, "AndroidSensorType")]
    api = yaml.safe_load(OPENAPI_PATH.read_text(encoding="utf-8"))
    for source in sources:
        identifier, platform = source["id"], source["platform"]
        membership, membership_enum = SOURCE_MEMBERSHIP[platform]
        if not re.fullmatch(rf"{platform}_[a-z][a-z0-9_]*", identifier):
            problems.append(f"{identifier}: an id must start with {platform}_ and be lowercase snake_case")
        if source["privacyClass"] not in privacy_defaults:
            problems.append(f"{identifier}: unknown privacy class {source['privacyClass']}")
        elif source["defaultEnabled"] and not privacy_defaults[source["privacyClass"]]:
            problems.append(f"{identifier}: {source['privacyClass']} is never enabled implicitly")
        # A study left at its defaults must ask the App Store iPhone build (the plain Screen Time app) for nothing it
        # lacks; otherwise that build tells every participant the study also asks for research-version data.
        if platform == "ios" and source["defaultEnabled"] and "app_store" not in source["builds"]:
            problems.append(f"{identifier}: a source the App Store build does not collect is off by default")
        for option in source["options"]:
            if option_platforms.get(option) != platform:
                problems.append(f"{identifier}: option {option} is not a {platform} CollectionSourceOption")
        if ("collectionCadence" in source["options"]) != source["intervalGated"]:
            problems.append(f"{identifier}: collectionCadence is accepted exactly by interval-gated sources")
        if ("sensorPolicy" in source["options"]) != bool(source.get("androidSensorType")):
            problems.append(f"{identifier}: sensorPolicy is accepted exactly by hardware-sensor sources")
        allowed = {value for value, _ in enum_values(schema, membership_enum)}
        if not set(source[membership]) <= allowed:
            problems.append(f"{identifier}: {membership} {source[membership]} outside {membership_enum}")
        row_fields = [source[field] for field in SOURCE_ROW_FIELDS]
        if not source["active"]:
            if any(row_fields) or source[membership] or source["defaultEnabled"] or source["consentGated"]:
                problems.append(f"{identifier}: a reserved source has no upload, table, export, build or default")
        elif not source[membership]:
            problems.append(f"{identifier}: an active source names the {membership} that collect it")
        elif source["producesRows"] != all(row_fields) or (not source["producesRows"] and any(row_fields)):
            problems.append(f"{identifier}: uploadPath, requestSchema, table and exportType are all set exactly when "
                            "the source produces rows")
        if source["exportType"] and source["exportType"] not in data_types:
            problems.append(f"{identifier}: unknown ParticipantDataType {source['exportType']}")
        if source["uploadPath"]:
            operation = (api["paths"].get(source["uploadPath"]) or {}).get("post")
            if operation is None:
                problems.append(f"{identifier}: OpenAPI has no POST {source['uploadPath']}")
            elif openapi_request_schema(operation) != source["requestSchema"]:
                problems.append(f"{identifier}: POST {source['uploadPath']} does not take {source['requestSchema']}")
            if f"/participant/{{participantId}}/{platform}" not in source["uploadPath"]:
                problems.append(f"{identifier}: upload path is not under /participant/{{participantId}}/{platform}")
        if platform == "android":
            registry_flavours = sorted(set(source["flavours"]) & set(ANDROID_FLAVOUR_REGISTRIES))
            if sorted(source["registry"]) != registry_flavours:
                problems.append(f"{identifier}: registry entries {sorted(source['registry'])} != flavours {registry_flavours}")
            for flavour, entry in source["registry"].items():
                if tuple(entry) != ANDROID_REGISTRY_KEYS:
                    problems.append(f"{identifier}: {flavour} registry keys must be {ANDROID_REGISTRY_KEYS}")
            if source["androidSensorType"] and source["androidSensorType"] not in sensor_types:
                problems.append(f"{identifier}: unknown AndroidSensorType {source['androidSensorType']}")
            if source["androidSensorType"]:
                if source["sensorSampling"] not in ("continuous", "onChange"):
                    problems.append(f"{identifier}: sensorSampling must be continuous or onChange")
            elif source["sensorSampling"] is not None:
                problems.append(f"{identifier}: only hardware sensors may declare sensorSampling")
    mapped_sensors = [source["androidSensorType"] for source in sources if source.get("androidSensorType")]
    if sorted(mapped_sensors) != sorted(sensor_types):
        problems.append("Every AndroidSensorType must map to exactly one Android source")
    # Sources may share an upload or table within their platform. Each table has one download.
    for field in ("uploadPath", "requestSchema", "table", "exportType"):
        owners: dict[str, list[dict[str, Any]]] = {}
        for source in sources:
            if source[field]:
                owners.setdefault(source[field], []).append(source)
        for value, group in owners.items():
            if len(group) == 1:
                continue
            names = [source["id"] for source in group]
            if len({source["platform"] for source in group}) > 1:
                problems.append(f"{field} {value} is shared across platforms by {names}")
            if field == "table" and len({source["exportType"] for source in group}) != 1:
                problems.append(f"table {value} must use one export type for {names}")
            if field == "exportType" and len({source["table"] for source in group}) != 1:
                problems.append(f"exportType {value} must refer to one table for {names}")
            if field != "exportType" and (not all(source["rows"] for source in group)
                                          or len({source["rows"] for source in group}) != len(group)):
                problems.append(f"{field} {value} is shared by {names}; each must name its own part in `rows`")
    source_exports = {source["exportType"] for source in sources if source["exportType"]}
    produced_by = {value: annotation(body, "producedBy") for value, body in enum_value_bodies(schema, "ParticipantDataType")}
    for data_type in sorted(data_types - source_exports - {"AppUsageSurvey"}):
        if produced_by[data_type] not in PRODUCERS:
            problems.append(f"ParticipantDataType {data_type} has no collection source and no producedBy "
                            f"({', '.join(PRODUCERS)})")
    for data_type, body in enum_value_bodies(schema, "ParticipantDataType"):
        if data_type in source_exports and produced_by[data_type]:
            problems.append(f"ParticipantDataType {data_type} has a collection source and producedBy")
        combines = annotation_value(body, "combines")
        if (combines is not None) != (produced_by[data_type] == "combined"):
            problems.append(f"ParticipantDataType {data_type}: combines is set exactly on combined files")
        for source_id in combines or []:
            if source_id not in {source["id"] for source in sources if source["active"]}:
                problems.append(f"ParticipantDataType {data_type} combines unknown source {source_id}")
    preset_names = {value for value, _ in enum_values(schema, "CollectionPreset")}
    for source in sources:
        if source["active"] and not all((source["label"], source["labelEs"], source["description"],
                                         source["descriptionEs"])):
            problems.append(f"{source['id']}: an active source needs label, labelEs, description and descriptionEs")
        if not set(source["presets"]) <= preset_names or (source["presets"] and not source["active"]):
            problems.append(f"{source['id']}: presets {source['presets']} must be CollectionPreset values on an active source")
    # Consent and delivery diagnostics are operational, never selectable study modules.
    source_paths = {source["uploadPath"] for source in sources if source["uploadPath"]}
    for path, operations in api["paths"].items():
        match = re.fullmatch(r"/chronicle/v4/study/\{studyId\}/participant/\{participantId\}/(android|ios)(/.*)?", path)
        if (match and "post" in operations and path not in source_paths
                and match.group(2) != "/collection-ack" and path not in {MOBILE_ROUTE + x[0] for x in OPERATIONAL_UPLOADS.values()}):
            problems.append(f"POST {path} is a device upload no collection source owns")
    schemas = api["components"]["schemas"]
    for enum_name in ("AndroidCollectionSource", "IosCollectionSource", "ParticipantDataType", "CollectionPlatform",
                      "AndroidFlavour", "IosBuild", "IosHealthKitQuantityType", "HealthConnectRecordType"):
        if (schemas.get(enum_name) or {}).get("enum") != [value for value, _ in enum_values(schema, enum_name)]:
            problems.append(f"OpenAPI {enum_name} enum must equal the ontology's values, in order")
    for platform, setting in (("android", "AndroidSourceSetting"), ("ios", "IosSourceSetting")):
        expected = {"enabled", "required", "consentEpoch"} | {
            option for option, owner in option_platforms.items() if owner == platform}
        if set((schemas.get(setting) or {}).get("properties") or {}) != expected:
            problems.append(f"OpenAPI {setting} properties must be enabled, required, consentEpoch and the {platform} options")
    if problems:
        raise ValueError("Collection source contract:\n  " + "\n  ".join(problems))


def android_sensor_mappings(sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    mappings = [{
        "androidSensorType": source["androidSensorType"],
        "collectionSource": source["id"],
        "collectionSourceEnum": source["enumName"],
        "active": source["active"],
        "displayOrder": source["sensorDisplayOrder"],
    } for source in sources if source["platform"] == "android" and source["androidSensorType"]]
    if any(mapping["displayOrder"] is None for mapping in mappings):
        raise ValueError("Every Android sensor source needs a sensorDisplayOrder")
    return sorted(mappings, key=lambda entry: entry["displayOrder"])


def public_source(source: dict[str, Any]) -> dict[str, Any]:
    """The source as other generators read it; Android registry contents live in the flavour files."""
    return {key: value for key, value in source.items() if key not in ("registry", "producesRows")}


def platform_contract(sources: list[dict[str, Any]], platform: str, schema: dict) -> dict[str, Any]:
    prefix = {"android": "Android", "ios": "Ios"}[platform]
    membership, membership_enum = SOURCE_MEMBERSHIP[platform]
    own = [source for source in sources if source["platform"] == platform]
    active = [source for source in own if source["active"]]
    return {
        f"{platform}CollectionSources": [public_source(source) for source in own],
        f"active{prefix}CollectionSources": [source["id"] for source in active],
        f"consentGated{prefix}CollectionSources": [source["id"] for source in active if source["consentGated"]],
        f"defaultEnabled{prefix}CollectionSources": [source["id"] for source in active if source["defaultEnabled"]],
        f"intervalGated{prefix}CollectionSources": [source["id"] for source in active if source["intervalGated"]],
        f"deviceDependent{prefix}CollectionSources": [source["id"] for source in active if source["deviceDependent"]],
        f"{platform}{membership.capitalize()}Sources": {
            group: [source["id"] for source in active if group in source[membership]]
            for group, _ in enum_values(schema, membership_enum)},
    }


def domain_contract(schema: dict) -> dict[str, Any]:
    sources = all_collection_sources(schema)
    return {
        "schemaVersion": "chronicle-domain-contracts/v2",
        "generatedBy": "scripts/generate-chronicle-contracts.py",
        "manualEdit": False,
        "sourceRepo": "chronicle-platform",
        "sourceFiles": {
            "linkml": {
                "path": "ontology/chronicle.linkml.yaml",
                "sha256": source_sha256(),
            },
            "fixtureRegistry": {
                "path": PAYLOAD_FIXTURE_REGISTRY.relative_to(ROOT).as_posix(),
                "sha256": hashlib.sha256(PAYLOAD_FIXTURE_REGISTRY.read_bytes()).hexdigest(),
            },
        },
        "contracts": {
            "synchronousExportLimits": synchronous_export_limits(schema),
            "enrollmentLockedSettings": list(enrollment_locked_fields(schema)),
            "decisionUnknownType": problem_type("DECISION_UNKNOWN"),
            "requestTooLargeType": problem_type("REQUEST_TOO_LARGE"),
            "participantDeviceAlreadyEnrolledCode": schema["constants"]["PARTICIPANT_DEVICE_ALREADY_ENROLLED_CODE"]["value"],
            "participantLimitReachedCode": schema["constants"]["PARTICIPANT_LIMIT_REACHED_CODE"]["value"],
            "collectionPlatforms": [value for value, _ in enum_values(schema, "CollectionPlatform")],
            **platform_contract(sources, "android", schema),
            **platform_contract(sources, "ios", schema),
            "collectionSourceOptions": {value: annotation(body, "platform")
                                        for value, body in enum_value_bodies(schema, "CollectionSourceOption")},
            "iosHealthKitQuantityTypes": [value for value, _ in enum_values(schema, "IosHealthKitQuantityType")],
            "privacyClasses": privacy_classes(schema),
            "sourceDeviceTypes": [value for value, _ in enum_values(schema, "SourceDeviceType")],
            "androidSensorTypes": [value for value, _ in enum_values(schema, "AndroidSensorType")],
            "androidSensorMappings": android_sensor_mappings(sources),
            "studyFeatures": [value for value, _ in enum_values(schema, "StudyFeature")],
            "participantDataTypes": [value for value, _ in enum_values(schema, "ParticipantDataType")],
            "researchExports": research_exports(schema, sources),
            "timeUseDiaryExports": time_use_diary_exports(schema),
            "participationStatuses": [value for value, _ in enum_values(schema, "ParticipationStatus")],
            "studyLifecycleStatuses": [value for value, _ in enum_values(schema, "StudyLifecycleStatus")],
            "consentTriggers": [value for value, _ in enum_values(schema, "ConsentTrigger")],
            "apiKeyScopes": [value for value, _ in enum_values(schema, "ApiKeyScope")],
            "androidUploadIssueCodes": [value for value, _ in enum_values(schema, "AndroidUploadIssueCode")],
            "participantFormKinds": [value for value, _ in enum_values(schema, "ParticipantFormKind")],
            "uploadTypes": [value for value, _ in enum_values(schema, "UploadType")],
            "fixtureRegistry": json.loads(PAYLOAD_FIXTURE_REGISTRY.read_text()),
        },
        "compatibility": {
            "unknownCollectionSources": "Device readers ignore a source id they do not know; a settings write that "
                                        "names an id outside its platform section, or an option the source does not "
                                        "accept, is refused.",
            "inactiveCollectionSources": "Reserved ids name a platform API no collector implements; they are never "
                                         "offered or enabled.",
            "generatedConsumers": "Generated consumers must preserve unknown-value handling appropriate to their "
                                  "platform boundary.",
        },
    }


def render_domain_json(schema: dict) -> str:
    return json.dumps(domain_contract(schema), indent=2) + "\n"


RESEARCH_FIELD_TYPES = {"text", "integer", "number", "boolean", "instant", "day", "array", "json"}


def research_exports(schema: dict, sources: list[dict[str, Any]]) -> dict[str, Any]:
    exports = {}
    for dataset, body in enum_value_bodies(schema, "ParticipantDataType"):
        fields = annotation_value(body, "exportFields")
        typed_only = annotation_value(body, "typedExportFields") or []
        range_field = annotation(body, "rangeField")
        if not isinstance(fields, list) or not fields or not isinstance(typed_only, list):
            raise ValueError(f"{dataset}: missing or invalid research export field list")
        names = set()
        for field in fields + typed_only:
            if (not isinstance(field, dict) or not re.fullmatch(r"[a-z][a-z0-9_]*", field.get("name", ""))
                    or field.get("type") not in RESEARCH_FIELD_TYPES or field["name"] in names
                    or not isinstance(field.get("nullable", False), bool)
                    or set(field) - {"name", "type", "nullable", "unit"}):
                raise ValueError(f"{dataset}: invalid or duplicate export field {field!r}")
            names.add(field["name"])
        if range_field not in {field["name"] for field in fields if field["type"] in {"instant", "day"}}:
            raise ValueError(f"{dataset}: invalid export range field {range_field!r}")
        exports[dataset] = {
            "rangeField": range_field,
            "filters": annotation_value(body, "filters") or [],
            "producedBy": annotation(body, "producedBy"),
            "combines": annotation_value(body, "combines") or [],
            "conditionalFields": annotation_value(body, "conditionalFields") or {},
            "sources": [source["id"] for source in sources if source["exportType"] == dataset],
            "fields": fields,
            "typedOnlyFields": typed_only,
        }
    return exports


DIARY_TYPED_COLUMN_TYPES = {"integer", "number"}


def time_use_diary_exports(schema: dict) -> dict[str, Any]:
    """Diary downloads keep chronicle-api's column titles; only the columns named here are numbers, the rest text."""
    exports = {}
    for dataset, body in enum_value_bodies(schema, "TimeUseDiaryDownloadDataType"):
        columns = annotation_value(body, "typedColumns")
        if not isinstance(columns, list) or not columns:
            raise ValueError(f"{dataset}: missing or invalid typedColumns")
        names = set()
        for column in columns:
            if (not isinstance(column, dict) or not isinstance(column.get("name"), str) or not column["name"].strip()
                    or column.get("type") not in DIARY_TYPED_COLUMN_TYPES or column["name"] in names
                    or not isinstance(column.get("nullable", False), bool)
                    or set(column) - {"name", "type", "nullable", "unit"}):
                raise ValueError(f"{dataset}: invalid or duplicate typed column {column!r}")
            names.add(column["name"])
        exports[dataset] = {"typedColumns": columns}
    return exports


def time_use_diary_export_outputs(schema: dict) -> dict[Path, str]:
    lines = generated_header("//") + [
        "",
        "package com.openlattice.chronicle.generated",
        "",
        "import com.openlattice.chronicle.timeusediary.TimeUseDiaryDownloadDataType",
        "",
        "internal data class TimeUseDiaryTypedColumn(val title: String, val type: ResearchFieldType, val nullable: Boolean)",
        "",
        "/** Diary download columns written as numbers; every other column of a diary download is text. */",
        "internal object TimeUseDiaryExportContracts {",
        "    private val typedColumns = mapOf(",
    ]
    for dataset, export in time_use_diary_exports(schema).items():
        lines.append(f"        TimeUseDiaryDownloadDataType.{dataset} to listOf(")
        for column in export["typedColumns"]:
            lines.append(f"            TimeUseDiaryTypedColumn({kotlin_string(column['name'])}, ResearchFieldType.{column['type'].upper()}, "
                         f"{'true' if column.get('nullable', False) else 'false'}),")
        lines.append("        ),")
    lines.extend([
        "    )",
        "",
        "    fun typedColumns(type: TimeUseDiaryDownloadDataType): List<TimeUseDiaryTypedColumn> = typedColumns.getValue(type)",
        "}",
        "",
    ])
    return {ROOT / "chronicle-server/src/main/kotlin/com/openlattice/chronicle/generated/TimeUseDiaryExportContracts.kt":
            "\n".join(lines)}


def research_export_outputs(schema: dict) -> dict[Path, str]:
    lines = generated_header("//") + [
        "",
        "package com.openlattice.chronicle.generated",
        "",
        "import com.openlattice.chronicle.study.ParticipantDataType",
        "",
        "internal enum class ResearchFieldType { " + ", ".join(sorted(RESEARCH_FIELD_TYPES)).upper() + " }",
        "",
        "internal data class ResearchExportField(val name: String, val type: ResearchFieldType)",
        "",
        "internal data class ResearchExportProjection(",
        "    val rangeField: String,",
        "    val fields: List<ResearchExportField>,",
        "    val typedOnlyFields: List<ResearchExportField> = emptyList(),",
        ")",
        "",
        "internal object ResearchExportContracts {",
        "    fun projection(type: ParticipantDataType): ResearchExportProjection = researchExportProjections.getValue(type)",
        "}",
        "",
        "private fun exportFields(vararg fields: Pair<String, ResearchFieldType>): List<ResearchExportField> =",
        "    fields.map { (name, type) -> ResearchExportField(name, type) }",
        "",
        "// One projection per data type, kept at file level: the table grows with the ontology, the object does not.",
        "private val researchExportProjections = mapOf(",
    ]
    for dataset, export in research_exports(schema, all_collection_sources(schema)).items():
        lines.extend([
            f"    ParticipantDataType.{dataset} to ResearchExportProjection(",
            f"        rangeField = {kotlin_string(export['rangeField'])},",
        ])
        for key in ("fields", "typedOnlyFields"):
            if not export[key]:
                continue
            lines.append(f"        {key} = exportFields(")
            for field in export[key]:
                lines.append(f"            {kotlin_string(field['name'])} to ResearchFieldType.{field['type'].upper()},")
            lines.append("        ),")
        lines.append("    ),")
    lines.extend([
        ")",
        "",
    ])
    return {ROOT / "chronicle-server/src/main/kotlin/com/openlattice/chronicle/generated/ResearchExportContracts.kt":
            "\n".join(lines)}


def expected_outputs(schema: dict) -> dict[Path, str]:
    return {
        path: (
            render_markdown(schema)
            if kind == "markdown"
            else render_typescript(schema)
            if kind == "typescript"
            else render_cue(schema)
            if kind == "cue"
            else render_domain_json(schema)
        )
        for path, kind in OUTPUTS.items()
    }


MODELS_KOTLIN = ROOT / "chronicle-models/src/main/kotlin/com/openlattice/chronicle"


def kdoc(text: str, indent: str = "") -> list[str]:
    text = " ".join(text.split())
    if not text:
        return []
    if "*/" in text:
        raise ValueError(f"KDoc text cannot contain */: {text}")
    words, lines, line = text.split(), [], ""
    for word in words:
        if line and len(line) + len(word) + 1 > 104:
            lines.append(line)
            line = word
        else:
            line = f"{line} {word}".strip()
    lines.append(line)
    if len(lines) == 1:
        return [f"{indent}/** {lines[0]} */"]
    return [f"{indent}/**", *[f"{indent} * {item}" for item in lines], f"{indent} */"]


def kotlin_set(values: list[str], prefix: str) -> str:
    return "emptySet()" if not values else "setOf(" + ", ".join(f"{prefix}.{value}" for value in values) + ")"


def kotlin_nullable_string(value: str | None) -> str:
    return "null" if value is None else kotlin_string(value)



def option_constant(option: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", option).upper()


def render_source_enum(schema: dict, platform: str, sources: list[dict[str, Any]]) -> str:
    name = COLLECTION_PLATFORMS[platform]
    membership, membership_enum = SOURCE_MEMBERSHIP[platform]
    label = {"android": "Android", "ios": "iOS"}[platform]
    lines = generated_header("//") + ["", "package com.openlattice.chronicle.collection", "",
        "import com.fasterxml.jackson.annotation.JsonCreator",
        "import com.fasterxml.jackson.annotation.JsonValue"]
    if platform == "android":
        lines.append("import com.openlattice.chronicle.android.AndroidSensorType")
    lines += ["import com.openlattice.chronicle.study.CollectionPreset",
              "import com.openlattice.chronicle.study.ParticipantDataType", "",
        *kdoc(str(schema["enums"][name].get("description") or "")),
        f"public enum class {name}(",
        "    @get:JsonValue override val id: String,",
        "    override val privacyClass: CollectionPrivacyClass,",
        "    override val active: Boolean,",
        "    override val consentGated: Boolean,",
        "    override val defaultEnabled: Boolean,",
        "    override val intervalGated: Boolean,",
        "    override val deviceDependent: Boolean,",
        "    override val options: Set<CollectionSourceOption>,",
        "    override val uploadPath: String?,",
        "    override val requestSchema: String?,",
        "    override val table: String?,",
        "    override val exportType: ParticipantDataType?,",
        f"    /** The {membership} whose {label} app collects this source; empty for a reserved id. */",
        f"    public val {membership}: Set<{membership_enum}>,",
        "    /** The name participants and researchers see, in English Title Case; null for a reserved id. */",
        "    public val label: String?,",
        "    /** The same name in formal Latin American Spanish; null for a reserved id. */",
        "    public val labelEs: String?,",
        "    /** What the data type records, in English, as consent and Details text say it. */",
        "    public val description: String,",
        "    /** The same description in Spanish; null for a reserved id. */",
        "    public val descriptionEs: String?,",
        "    /** The study presets that turn this source on, each as Required. */",
        "    public val presets: Set<CollectionPreset>,"]
    if platform == "android":
        lines += ["    /** The hardware sensor this source samples; `null` for every other source. */",
                  "    public val sensorType: AndroidSensorType?,"]
    lines.append(") : CollectionSource {")
    for source in sources:
        lines += kdoc(f"{source['description']} API: {source['api']}.", "    ")
        lines += [f"    {source['enumName']}(",
            f"        id = {kotlin_string(source['id'])},",
            f"        privacyClass = CollectionPrivacyClass.{source['privacyClass']},",
            f"        active = {str(source['active']).lower()},",
            f"        consentGated = {str(source['consentGated']).lower()},",
            f"        defaultEnabled = {str(source['defaultEnabled']).lower()},",
            f"        intervalGated = {str(source['intervalGated']).lower()},",
            f"        deviceDependent = {str(source['deviceDependent']).lower()},",
            f"        options = {kotlin_set([option_constant(option) for option in source['options']], 'CollectionSourceOption')},",
            f"        uploadPath = {kotlin_nullable_string(source['uploadPath'])},",
            f"        requestSchema = {kotlin_nullable_string(source['requestSchema'])},",
            f"        table = {kotlin_nullable_string(source['table'])},",
            "        exportType = " + (f"ParticipantDataType.{source['exportType']}" if source["exportType"] else "null") + ",",
            f"        {membership} = {kotlin_set(source[membership], membership_enum)},",
            f"        label = {kotlin_nullable_string(source['label'])},",
            f"        labelEs = {kotlin_nullable_string(source['labelEs'])},",
            f"        description = {kotlin_string(source['description'])},",
            f"        descriptionEs = {kotlin_nullable_string(source['descriptionEs'])},",
            f"        presets = {kotlin_set(source['presets'], 'CollectionPreset')},"]
        if platform == "android":
            lines.append("        sensorType = " + (f"AndroidSensorType.{source['androidSensorType']}"
                                                    if source["androidSensorType"] else "null") + ",")
        lines.append("    ),")
    lines += ["    ;", "",
        f"    override val platform: CollectionPlatform get() = CollectionPlatform.{platform}", "",
        "    public companion object {",
        f"        private val BY_ID: Map<String, {name}> = entries.associateBy {{ it.id }}", "",
        "        /** Resolves a wire id; `null` for an id this build does not know (device readers ignore it). */",
        "        @JvmStatic",
        f"        public fun fromIdOrNull(id: String): {name}? = BY_ID[id]", "",
        "        @JvmStatic",
        "        @JsonCreator",
        f"        public fun fromId(id: String): {name} =",
        f"            BY_ID[id] ?: throw IllegalArgumentException(\"Unknown {label} collection source: \" + id)", "",
        "        /** Sources a collector implements, in ontology order. */",
        "        @JvmStatic",
        f"        public val activeSources: Set<{name}> = entries.filterTo(LinkedHashSet()) {{ it.active }}"]
    if platform == "android":
        lines += ["",
            "        /** The source that samples [type]. */",
            "        @JvmStatic",
            f"        public fun forSensor(type: AndroidSensorType): {name} = entries.single {{ it.sensorType == type }}"]
    lines += ["    }", "}", ""]
    return "\n".join(lines)


def render_simple_enum(schema: dict, enum_name: str, package: str, *, wire_property: str | None = None,
                       creator: str = "from", wire_annotation: str | None = None,
                       parameters: tuple[tuple[str, str, Callable[[str, dict], str]], ...] = (),
                       imports: tuple[str, ...] = (), constant: Callable[[str, dict], str] | None = None) -> str:
    """A generated Kotlin enum: one constant per ontology value, with optional properties rendered per value."""
    header = generated_header("//") + ["", f"package com.openlattice.chronicle.{package}", ""]
    if wire_property:
        imports = ("com.fasterxml.jackson.annotation.JsonCreator", "com.fasterxml.jackson.annotation.JsonValue", *imports)
    if imports:
        header += [f"import {item}" for item in sorted(imports)] + [""]
    signature = [f"    @get:JsonValue public val {wire_property}: String,"] if wire_property else []
    signature += [f"    public val {name}: {kotlin_type}," for name, kotlin_type, _ in parameters]
    lines = header + kdoc(str(schema["enums"][enum_name].get("description") or ""))
    lines.append(f"public enum class {enum_name}" + ("(\n" + "\n".join(signature) + "\n) {" if signature else " {"))
    for value, body in enum_value_bodies(schema, enum_name):
        name = constant(value, body) if constant else (annotation(body, "enumName") or value)
        wire = annotation(body, wire_annotation) if wire_annotation else value
        arguments = ([kotlin_string(wire)] if wire_property else []) + [render(value, body) for _, _, render in parameters]
        lines += kdoc(str(body.get("description") or ""), "    ")
        lines.append(f"    {name}" + (f"({', '.join(arguments)})" if arguments else "") + ",")
    lines.append("    ;")
    if wire_property:
        lines += ["", "    public companion object {",
            f"        private val BY_VALUE: Map<String, {enum_name}> = entries.associateBy {{ it.{wire_property} }}", "",
            "        @JvmStatic",
            "        @JsonCreator",
            f"        public fun {creator}(value: String): {enum_name} =",
            f"            BY_VALUE[value] ?: throw IllegalArgumentException(\"Unknown {enum_name}: \" + value)",
            "    }"]
    lines += ["}", ""]
    return "\n".join(lines)


STORAGE_MIGRATIONS = ROOT / "chronicle-server/src/main/resources/db/storage"
STORAGE_CODE_LISTS = ("UploadFamily", "SensorBurstCodec", "UsageZoneProvenance", "ReceiptProvenance")


def storage_entries(schema: dict, enums: tuple[str, ...]) -> list[tuple[int, str, dict]]:
    # Codes are persisted in backups. Declaration order must never define their meaning.
    entries = {}
    for enum in enums:
        for name, body in enum_value_bodies(schema, enum):
            code = annotation_int(body, "storageCode")
            if code is None or not 1 <= code <= 32767 or code in entries:
                raise ValueError(f"{enum}.{name} needs a unique positive smallint storageCode, got {code}")
            if not re.fullmatch(r"[a-z][a-z0-9_-]*", name):
                raise ValueError(f"Invalid storage identifier {name!r}")
            entries[code] = (name, body)
    return [(code, *entries[code]) for code in sorted(entries)]


def ios_battery_contract(schema: dict) -> str:
    source = schema["enums"]["IosCollectionSource"]["permissible_values"]["ios_battery"]
    if annotation(source, "requestSchema") != "IosBatteryEvent":
        raise ValueError("Battery wire schema must match the iOS battery request")
    values = json.loads(STORAGE_RECORD_VALUES.read_text())
    states = [f"    BATTERY_STATE_{name.upper()} = {code};"
              for family, code, name in values if family == "ios_battery.state"]
    return "\n".join(generated_header("//")) + """
syntax = "proto3";
package com.openlattice.chronicle.ios;
option java_multiple_files = true;
option swift_prefix = "CH";

message IosBatteryUpload {
  repeated IosBatteryRecord records = 1;
  optional string producer_version = 2;
  optional string distribution = 3;
  optional string build_number = 4;
}

message IosBatteryRecord {
  enum BatteryState {
    BATTERY_STATE_UNSPECIFIED = 0;
""" + "\n".join(states) + """
  }
  enum Observation {
    OBSERVATION_UNSPECIFIED = 0;
    OBSERVATION_NOTIFICATION = 1;
    OBSERVATION_LAUNCH_SNAPSHOT = 2;
  }
  optional bytes record_id = 1;
  optional sint64 recorded_at_seconds = 2;
  optional int32 recorded_at_nanos = 3;
  optional sint32 offset_seconds = 4;
  optional string timezone = 5;
  reserved 6;
  optional double level = 7; // Missing means unknown. Zero is a measurement.
  optional BatteryState state = 8;
  optional bool low_power_mode = 9;
  optional Observation observed_by = 10;
  optional bytes erasure_operation_id = 11;
  reserved 12, 13;
}
"""


def burst_contract(schema: dict) -> str:
    sources = [
        f"  {name.upper()} = {code};"
        for code, name, body in storage_entries(schema, ("AndroidCollectionSource",))
        if annotation(body, "androidSensorType") is not None
    ]
    # Protocol numbers are stable across releases. Keep presence even for legal zero values.
    return "\n".join(generated_header("//")) + """
syntax = "proto3";
package com.openlattice.chronicle.sensor;
option java_multiple_files = true;

enum SensorSource {
  SENSOR_SOURCE_UNSPECIFIED = 0;
""" + "\n".join(sources) + """
}

message SensorTime {
  optional sint64 seconds = 1;
  optional int32 nanos = 2;
}

message SensorBuild {
  optional string distribution = 1;
  optional string version = 2;
  optional string build_number = 3;
}

message SensorBurst {
  optional SensorSource source = 1;
  optional int64 capture_seq = 2;
  SensorTime burst_start = 3;
  optional string timezone = 4;
  optional sint32 offset_seconds = 5;
  SensorBuild build = 6;
  repeated sint64 delta_ns = 7 [packed = true];
  optional uint32 value_count = 8;
  repeated fixed32 values = 9 [packed = true]; // axis-major raw IEEE 754 bits
  repeated sint32 accuracy = 10 [packed = true]; // -128 indicates unavailable accuracy
  optional bytes erasure_operation_id = 11;
}

message SensorUpload {
  repeated SensorBurst bursts = 1;
}
"""


def record_codes(rows: list) -> list[str]:
    """Append explicit codes only. Historical spellings remain distinct within each V17 column."""
    if not isinstance(rows, list) or not rows:
        raise ValueError("Expected nonempty storage record values")
    names, codes = set(), {}
    for row in rows:
        if not isinstance(row, list) or len(row) != 3:
            raise ValueError(f"Expected [table.column, code, name], got {row!r}")
        column, code, name = row
        if (not isinstance(column, str) or not re.fullmatch(r"[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*", column)
                or type(code) is not int or not 1 <= code <= 32767
                or not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name)):
            raise ValueError(f"Invalid storage record value {row!r}")
        if (column, code) in codes or (column, name) in names:
            raise ValueError(f"Duplicate storage record code or name {row!r}")
        codes[column, code] = name
        names.add((column, name))
    return [f"    ('{column}', {code}, '{name}')" for (column, code), name in sorted(codes.items())]


def storage_code_sql(source: Path, codes: list[str]) -> str:
    # Skip exact matches. A reassignment must hit a unique constraint, never rewrite history.
    return "\n".join(generated_header("--", source)) + """

INSERT INTO public.code_values (code_list, code, name)
SELECT code_list, code, name FROM (VALUES
""" + ",\n".join(codes) + """
) AS incoming(code_list, code, name)
EXCEPT SELECT code_list, code, name FROM public.code_values;
"""


def usage_event_sources(schema: dict) -> tuple[str, str]:
    """Generate the routing of every Android usage-log entry and Chronicle-recorded row to the one data type that owns
    it (work order 19 Dec, section 2), and the stream-status grouping of chronicle_usage_events."""
    log, original, rows, combined = {}, {}, {}, {}
    class_types: dict[str, list[int]] = {}
    for _, name, body in storage_entries(schema, ("AndroidCollectionSource",)):
        for key, target in (("usageLogTypes", log), ("originalChronicleUsageLogTypes", original),
                            ("chronicleRowTypes", rows), ("combinedFileRowTypes", combined)):
            types = annotation_value(body, key)
            if types is None:
                continue
            if not isinstance(types, list) or not types or not annotation_bool(body, "consentGated"):
                raise ValueError(f"Invalid {key} for {name}: {types!r}")
            for code in types:
                if type(code) is not int or not 0 <= code <= 2147483647 or code in target:
                    raise ValueError(f"Invalid or repeated {key} code for {name}: {code!r}")
                if key != "combinedFileRowTypes" and key != "originalChronicleUsageLogTypes" and code in log | rows:
                    raise ValueError(f"Code {code} of {name} already has an owner")
                target[code] = name
        for key in ("serviceClassUsageLogTypes", "activityClassUsageLogTypes", "standbyBucketUsageLogTypes"):
            if annotation_value(body, key) is not None:
                class_types[key] = list(annotation_value(body, key))
    if sorted(log) != list(range(32)) or sorted(original) != list(range(32)):
        raise ValueError("Every usage-log type 0-31 needs exactly one owner, with and without the Original Chronicle switch")
    if any(code < 0x10000 for code in rows) or any(code >= 0x10000 for code in log):
        raise ValueError("Usage-log types are below 0x10000; Chronicle's own row codes are at or above it")
    for code, name in combined.items():
        if (log.get(code) if code < 0x10000 else rows.get(code)) != name:
            raise ValueError(f"Combined-file code {code} of {name} is not owned by {name}")
    if set(class_types["serviceClassUsageLogTypes"]) - {c for c, n in log.items() if n == "android_usage_events"}:
        raise ValueError("Service class types must be App Usage types")

    def enum(name: str) -> str:
        return "AndroidCollectionSource." + source_enum_name("android", name)

    def grouped(mapping: dict[int, str], indent: str) -> list[str]:
        owners: dict[str, list[int]] = {}
        for code, name in sorted(mapping.items()):
            owners.setdefault(name, []).append(code)
        return [f"{indent}{', '.join(map(str, codes))} -> {enum(name)}" for name, codes in owners.items()]

    def int_set(codes: list[int]) -> str:
        return "setOf(" + ", ".join(map(str, sorted(codes))) + ")"

    combined_by_source: dict[str, list[int]] = {}
    for code, name in sorted(combined.items()):
        combined_by_source.setdefault(name, []).append(code)
    kotlin = "\n".join(generated_header("//") + [
        "", "package com.openlattice.chronicle.collection", "",
        "/** Usage-log types (UsageEvents.Event types) whose class name is the foreground service class. */",
        f"public val SERVICE_CLASS_USAGE_LOG_TYPES: Set<Int> = {int_set(class_types['serviceClassUsageLogTypes'])}", "",
        "/** Usage-log types whose class name is the In-App Sections value (the activity class). */",
        f"public val ACTIVITY_CLASS_USAGE_LOG_TYPES: Set<Int> = {int_set(class_types['activityClassUsageLogTypes'])}", "",
        "/** Usage-log types whose App Usage row keeps the standby bucket (UsageEvents.Event.getAppStandbyBucket). */",
        f"public val STANDBY_BUCKET_USAGE_LOG_TYPES: Set<Int> = {int_set(class_types['standbyBucketUsageLogTypes'])}", "",
        "/**",
        " * The one data type that owns a usage-log entry of [type], or null when it is not stored: a type Android adds",
        " * later (above 31) stays off until reviewed. With [originalChronicle] every type 0-31 belongs to App Usage, as",
        " * previous Chronicle collected it.",
        " */",
        "public fun usageLogSource(type: Int, originalChronicle: Boolean): AndroidCollectionSource? =",
        "    if (originalChronicle) {",
        "        when (type) {", *grouped(original, "            "), "            else -> null", "        }",
        "    } else {",
        "        when (type) {", *grouped(log, "            "), "            else -> null", "        }",
        "    }", "",
        "/** The data type that owns a row Chronicle records itself (package `android`, code 0x10000 and above). */",
        "public fun usageSnapshotSource(packageName: String, type: Int): AndroidCollectionSource? =",
        '    if (packageName != "android") null else when (type) {',
        *grouped(rows, "        "), "        else -> null", "    }", "",
        "/** The row types of each data type that the combined Android usage file carries. */",
        "public val COMBINED_FILE_ROW_TYPES: Map<AndroidCollectionSource, Set<Int>> = mapOf(",
        *[f"    {enum(name)} to {int_set(codes)}," for name, codes in combined_by_source.items()], ")", "",
        "/**",
        " * The class name an App Usage row keeps: the foreground service class on types 19 and 20, except under the",
        " * Original Chronicle switch; null on every other type (the activity class belongs to In-App Sections).",
        " */",
        "public fun appUsageServiceClass(type: Int, className: String?, originalChronicle: Boolean): String? =",
        "    if (!originalChronicle && type in SERVICE_CLASS_USAGE_LOG_TYPES) className?.takeIf { it.isNotEmpty() } else null",
        "",
        "/** The In-App Sections value of a usage-log entry: its activity class on types 1, 2 and 23 while In-App Sections is on. */",
        "public fun inAppSection(type: Int, className: String?, inAppSectionsOn: Boolean): String? =",
        "    if (inAppSectionsOn && type in ACTIVITY_CLASS_USAGE_LOG_TYPES) className?.takeIf { it.isNotEmpty() } else null",
        "",
    ])
    status = "\n".join([
        "", "-- Stream status only. chronicle_usage_events holds App Usage rows alone; every other data type has its table.",
        "CREATE OR REPLACE FUNCTION public.chronicle_usage_source(package_name text, event_code integer)",
        "RETURNS text LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$",
        "SELECT 'android_usage_events'::text", "$$;", "",
    ])
    return kotlin, status


def storage_outputs(schema: dict) -> dict[Path, str]:
    codes, families = [], set()
    for enum in STORAGE_CODE_LISTS:
        for code, name, _ in storage_entries(schema, (enum,)):
            codes.append(f"    ('{enum}', {code}, '{name}')")
            if enum == "UploadFamily":
                families.add(name)
    registry = json.loads(PAYLOAD_FIXTURE_REGISTRY.read_text())
    missing = {entry["family"] for entry in registry["families"]} - families
    if missing:
        raise ValueError(f"Missing upload family storage codes for {sorted(missing)}")

    sources = []
    for code, name, body in storage_entries(schema, tuple(COLLECTION_PLATFORMS.values())):
        active = str(annotation_bool(body, "active")).lower()
        sensor = str(annotation(body, "androidSensorType") is not None).lower()
        sources.append(f"    ({code}, '{name}', {active}, {sensor})")
    # Operational stream only: the hardware-sensor list, reported while a hardware sensor is on. Never a setting.
    sources.append("    (6, 'android_sensor_availability', true, false)")
    header = "\n".join(generated_header("--")) + "\n\n"
    records = record_codes(json.loads(STORAGE_RECORD_VALUES.read_text()))
    usage_consent, usage_status = usage_event_sources(schema)
    return {
        MODELS_KOTLIN / "collection/UsageEventConsent.kt": usage_consent,
        ROOT / "chronicle-server/src/main/proto/sensor_upload.proto": burst_contract(schema),
        ROOT / "chronicle-server/src/main/proto/ios_battery_upload.proto": ios_battery_contract(schema),
        ROOT / "chronicle/app/src/main/proto/sensor_upload.proto": burst_contract(schema),
        STORAGE_MIGRATIONS / "R__code_values.sql": storage_code_sql(SCHEMA_PATH, codes),
        STORAGE_MIGRATIONS / "R__record_codes.sql": storage_code_sql(STORAGE_RECORD_VALUES, records),
        STORAGE_MIGRATIONS / "R__sources.sql": header + """MERGE INTO public.sources AS existing
USING (VALUES
""" + ",\n".join(sources) + """
) AS incoming(source_id, name, is_active, is_sensor)
ON existing.source_id = incoming.source_id AND existing.name = incoming.name
    AND existing.is_sensor = incoming.is_sensor
WHEN MATCHED AND existing.is_active <> incoming.is_active THEN UPDATE SET is_active = incoming.is_active
WHEN NOT MATCHED THEN INSERT (source_id, name, is_active, is_sensor)
    VALUES (incoming.source_id, incoming.name, incoming.is_active, incoming.is_sensor);
""" + usage_status,
    }


def collection_source_outputs(schema: dict) -> dict[Path, str]:
    sources = all_collection_sources(schema)
    collection = MODELS_KOTLIN / "collection"
    outputs = {collection / f"{name}.kt": render_source_enum(schema, platform, [s for s in sources if s["platform"] == platform])
               for platform, name in COLLECTION_PLATFORMS.items()}
    outputs[collection / "CollectionPlatform.kt"] = render_simple_enum(
        schema, "CollectionPlatform", "collection", imports=("com.openlattice.chronicle.sources.SourceDeviceType",),
        parameters=(("sourceDeviceType", "SourceDeviceType",
                     lambda value, body: f"SourceDeviceType.{annotation(body, 'sourceDeviceType')}"),))
    outputs[collection / "AndroidFlavour.kt"] = render_simple_enum(schema, "AndroidFlavour", "collection")
    outputs[collection / "IosBuild.kt"] = render_simple_enum(schema, "IosBuild", "collection")
    outputs[collection / "CollectionSourceOption.kt"] = render_simple_enum(
        schema, "CollectionSourceOption", "collection", constant=lambda value, body: option_constant(value),
        parameters=(("field", "String", lambda value, body: kotlin_string(value)),
                    ("platform", "CollectionPlatform", lambda value, body: f"CollectionPlatform.{annotation(body, 'platform')}")))
    outputs[collection / "IosHealthKitQuantityType.kt"] = render_simple_enum(
        schema, "IosHealthKitQuantityType", "collection", wire_property="identifier", creator="fromIdentifier")
    outputs[collection / "HealthConnectRecordType.kt"] = render_simple_enum(
        schema, "HealthConnectRecordType", "collection", wire_property="id", creator="fromId")
    outputs[collection / "CollectionPrivacyClass.kt"] = render_simple_enum(
        schema, "CollectionPrivacyClass", "collection",
        parameters=(("defaultEnabled", "Boolean", lambda value, body: str(annotation_bool(body, "defaultEnabled")).lower()),))
    outputs[MODELS_KOTLIN / "study/ParticipantDataType.kt"] = render_simple_enum(
        schema, "ParticipantDataType", "study")
    outputs[MODELS_KOTLIN / "study/CollectionPreset.kt"] = render_simple_enum(schema, "CollectionPreset", "study")
    outputs[MODELS_KOTLIN / "study/SharedDeviceUseAnswer.kt"] = render_simple_enum(
        schema, "SharedDeviceUseAnswer", "study", wire_property="wireValue", creator="fromWireValue",
        wire_annotation="wireValue",
        parameters=(("labelEs", "String", lambda value, body: kotlin_string(annotation(body, "labelEs"))),))
    outputs[MODELS_KOTLIN / "study/DeviceSharingStatus.kt"] = render_simple_enum(
        schema, "DeviceSharingStatus", "study", wire_property="wireValue", creator="fromWireValue",
        wire_annotation="wireValue")
    outputs.update(android_registry_outputs(sources))
    outputs[SOURCE_ID_RULE] = render_source_id_rule(sources)
    return outputs


def registry_json(value: Any) -> str:
    return json.dumps(value, separators=(", ", ": "), ensure_ascii=False)


def android_registry_outputs(sources: list[dict[str, Any]]) -> dict[Path, str]:
    """Each flavour's approved-module registry, which chronicle/app/build.gradle hashes into BuildConfig."""
    outputs = {}
    for flavour, path in ANDROID_FLAVOUR_REGISTRIES.items():
        entries = [source for source in sources if source["platform"] == "android" and flavour in source["registry"]]
        modules = []
        for source in entries:
            entry = source["registry"][flavour]
            modules.append("    {\n" + ",\n".join(
                [f"      \"id\": {registry_json(source['id'])}"] +
                [f"      {registry_json(key)}: {registry_json(entry[key])}" for key in ANDROID_REGISTRY_KEYS]) + "\n    }")
        outputs[path] = ("{\n  \"schemaVersion\": 1,\n"
                         f"  \"distribution\": {registry_json(flavour.upper())},\n"
                         "  \"destinationPolicy\": \"module_declared_destinations_only\",\n"
                         "  \"modules\": [\n" + ",\n".join(modules) + "\n  ]\n}\n")
    return outputs


def render_source_id_rule(sources: list[dict[str, Any]]) -> str:
    patterns = "".join(f"    - pattern: '\"{source['id']}\"'\n" for source in sources)
    return (
        "# Generated by scripts/generate-chronicle-contracts.py from ontology/chronicle.linkml.yaml. Do not edit by hand.\n"
        "#\n"
        "# Collection source ids are AndroidCollectionSource / IosCollectionSource references, not raw string literals.\n"
        "# Each id is declared once, in the generated enums; wire and diagnostics code uses <Enum>.<CONST>.id. A raw\n"
        "# literal such as \"android_usage_events\" in collection code duplicates the id namespace and silently drifts\n"
        "# from the ontology. Test code is excluded: it asserts on the raw wire literals.\n"
        "id: collection-source-id-no-raw-string\n"
        "language: Kotlin\n"
        "note: |\n"
        "  Blind spots: Only literals in the configured collection paths match; computed strings and copied identifiers "
        "with other spellings are not resolved.\n"
        "severity: error\n"
        "message: >\n"
        "  Use an AndroidCollectionSource or IosCollectionSource constant, not a raw source-id string literal.\n"
        "  Source ids are declared once, in the enums generated from the ontology;\n"
        "  wire/diagnostics code must reference <Enum>.<CONST>.id.\n"
        "files:\n"
        "  - \"**/collection/**/*.kt\"\n"
        "ignores:\n"
        "  # The generated enums are the single sanctioned declaration of the literals.\n"
        "  - \"**/AndroidCollectionSource.kt\"\n"
        "  - \"**/IosCollectionSource.kt\"\n"
        "  - \"**/src/test*/**\"\n"
        "  - \"**/src/androidTest*/**\"\n"
        "rule:\n"
        "  # Log labels and WorkManager unique names are not wire ids (same exemption as\n"
        "  # tests/security/contract-drift-diff.py).\n"
        "  not:\n"
        "    any:\n"
        "      - inside: { kind: value_argument, regex: '^label\\s*=', stopBy: end }\n"
        "      - inside: { kind: property_declaration, regex: '\\bval\\s+label\\s*=', stopBy: end }\n"
        "      - inside: { kind: property_declaration, regex: 'WORK_NAME', stopBy: end }\n"
        "  any:\n" + patterns)


def consent_policy_outputs(schema: dict) -> dict[Path, str]:
    lines = generated_header("//") + ["", "package com.openlattice.chronicle.generated", "",
        "public object CollectionConsentContracts {",
        f"    public const val COLLECTION_ACK_REJECTED_CODE: String = {json.dumps(schema['constants']['COLLECTION_ACK_REJECTED_CODE']['value'])}",
        "}", ""]
    headers =generated_header("//") + ["", "package com.openlattice.chronicle.generated", "", "public object ChronicleHeaders {"]
    headers += [f"    public const val {name}: String = {json.dumps(schema['constants'][name]['value'])}"
                for name in header_fields(schema)]
    headers += ["}", ""]
    attempts = generated_header("//") + ["", "package com.openlattice.chronicle.generated", "",
        "public object EnrollmentAttemptContracts {"]
    attempts += [f"    public const val {name}: String = {json.dumps(schema['constants'][name]['value'])}"
                 for name in ("ENROLLMENT_CANCELLED_CODE", "ENROLLMENT_CODE_ALREADY_USED_CODE", "ENROLLMENT_STUDY_CHANGED_CODE",
                              "PARTICIPANT_DEVICE_ALREADY_ENROLLED_CODE", "PARTICIPANT_LIMIT_REACHED_CODE")]
    attempts += ["}", ""]
    metadata = generated_header("//") + ["", "package com.openlattice.chronicle.generated", "",
        "public object SessionMetadataFields {",
        f"    public const val IDLE_WINDOW_MS: String = {json.dumps(schema['constants']['SESSION_IDLE_WINDOW_MS_FIELD']['value'])}",
        "}", ""]
    return {ROOT / "chronicle-models/src/main/kotlin/com/openlattice/chronicle/generated/CollectionConsentContracts.kt": "\n".join(lines),
            ROOT / "chronicle-models/src/main/kotlin/com/openlattice/chronicle/generated/ChronicleHeaders.kt": "\n".join(headers),
            ROOT / "chronicle-models/src/main/kotlin/com/openlattice/chronicle/generated/EnrollmentAttemptContracts.kt": "\n".join(attempts),
            ROOT / "chronicle-models/src/main/kotlin/com/openlattice/chronicle/generated/SessionMetadataFields.kt": "\n".join(metadata)}


def collection_rewrite_functions() -> str:
    """V11's chronicle_collection_*_v3 functions as pg_temp copies (CREATE OR REPLACE, so a pooled session can run the
    verification twice), in the migration's order, each calling the others' copies."""
    migration = COLLECTION_REWRITE_MIGRATION.read_text()
    blocks = [match.group(0) for match in COLLECTION_REWRITE_FUNCTION.finditer(migration)]
    defined = re.findall(r"^CREATE FUNCTION public\.(chronicle_collection_\w+)\(", migration, re.M)
    if not blocks or len(blocks) != len(defined):
        raise ValueError(f"cannot read every collection rewrite function from {COLLECTION_REWRITE_MIGRATION}")
    sql = "\n\n".join(blocks).replace("CREATE FUNCTION public.", "CREATE OR REPLACE FUNCTION pg_temp.")
    sql = sql.replace("public.chronicle_collection_", "pg_temp.chronicle_collection_")
    return f"-- Session copies of {COLLECTION_REWRITE_MIGRATION.name}'s collection rewrite functions.\n" + sql


def restore_checkpoint_outputs() -> dict[Path, str]:
    outputs = {}
    parts = {name: path.read_text().strip() for name, path in RESTORE_CHECKPOINT_PARTS.items()}
    parts["COLLECTION_REWRITE_FUNCTIONS_SQL"] = collection_rewrite_functions()
    for template in RESTORE_CHECKPOINT_TEMPLATES:
        sql = template.read_text()
        for name, part in parts.items():
            sql = sql.replace(f"@{name}@", part)
        for called in set(re.findall(r"pg_temp\.(chronicle_collection_\w+)\(", sql)):
            if f"CREATE OR REPLACE FUNCTION pg_temp.{called}(" not in sql:
                raise ValueError(f"{template.name} calls pg_temp.{called} without its copy")
        sql = f"-- Generated from {template.relative_to(ROOT)} by scripts/generate-chronicle-contracts.py.\n" + sql
        outputs[template.with_suffix("")] = sql
        outputs[ROOT / "chronicle-server/src/test/resources" / template.stem] = sql
    return outputs


def api_constraint_outputs(schema: dict) -> dict[Path, str]:
    """Generate shared scalar limits from the published request schemas."""
    schemas = yaml.safe_load(OPENAPI_PATH.read_text())["components"]["schemas"]
    rule = schemas["BatterySample"]["properties"]["producerVersion"]
    # Every iOS source record carries the collector version under the one BatterySample constraint.
    for source in all_collection_sources(schema):
        record = source["requestSchema"]
        # Envelopes carry rows, not one record; the diagnostics envelope's events are Chronicle's own, not collected.
        if source["platform"] != "ios" or not record or record in ("ScreenTimeUsageEnvelope", "IosUploadDiagnostics"):
            continue
        if (schemas[record]["properties"].get("producerVersion") or {}).get("allOf") != [
            {"$ref": "#/components/schemas/BatterySample/properties/producerVersion"}
        ]:
            raise ValueError(f"{record}.producerVersion must reuse BatterySample's constraint")
    zone_limit = schemas["AndroidSensorSample"]["properties"]["timezone"]["x-maxLengthUtf16"]
    for name, model in schemas.items():
        for key, field in model.get("properties", {}).items():
            if key in ("timezone", "zone", "timezoneIdentifier") and (
                field.get("maxLength") != zone_limit or field.get("x-maxLengthUtf16") != zone_limit
            ):
                raise ValueError(f"{name}.{key} must use the shared captured time zone limit")
    zone = generated_header("//", OPENAPI_PATH) + ["", "package com.openlattice.chronicle.generated", "",
        f"public const val MAX_CAPTURED_ZONE_LENGTH: Int = {zone_limit}", ""]
    app_version = {name: schemas[name]["properties"]["appVersion"]["x-maxLengthUtf16"]
                   for name in ("AndroidCollectionAcknowledgment", "IosCollectionAcknowledgment")}
    if len(set(app_version.values())) != 1:
        raise ValueError(f"Both acknowledgments must bound appVersion alike: {app_version}")
    lines = generated_header("//", OPENAPI_PATH) + ["", "package com.openlattice.chronicle.generated", "",
        "public object ProducerVersionConstraints {",
        f"    public const val MAX_LENGTH: Int = {rule['maxLength']}",
        "    public const val PATTERN: String =",
        f"        {json.dumps(rule['pattern'])}", "}", ""]
    diagnostic = generated_header("//", OPENAPI_PATH) + ["", "package com.openlattice.chronicle.generated", "",
        "public object UploadDiagnosticConstraints {",
        f"    public const val MAX_ISSUE_CODE_LENGTH: Int = {schemas['AndroidUploadDiagnosticEvent']['properties']['issueCode']['maxLength']}",
        f"    public const val MAX_ERROR_TYPE_LENGTH: Int = {schemas['AndroidUploadDiagnosticEvent']['properties']['errorType']['maxLength']}",
        "}", ""]
    acknowledgment = generated_header("//", OPENAPI_PATH) + ["", "package com.openlattice.chronicle.generated", "",
        "public object CollectionAcknowledgmentConstraints {",
        f"    public const val MAX_APP_VERSION_UTF16_LENGTH: Int = {app_version['AndroidCollectionAcknowledgment']}",
        "}", ""]
    return {ROOT / "chronicle-models/src/main/kotlin/com/openlattice/chronicle/generated/CapturedZoneConstraints.kt": "\n".join(zone),
            ROOT / "chronicle-models/src/main/kotlin/com/openlattice/chronicle/generated/ProducerVersionConstraints.kt": "\n".join(lines),
            ROOT / "chronicle-models/src/main/kotlin/com/openlattice/chronicle/generated/UploadDiagnosticConstraints.kt": "\n".join(diagnostic),
            ROOT / "chronicle-models/src/main/kotlin/com/openlattice/chronicle/generated/CollectionAcknowledgmentConstraints.kt": "\n".join(acknowledgment)}


def current_graph() -> list[dict]:
    """Scan current source and schema inputs on every query, including in a running explorer."""
    edges = storage_dependencies.scan(ROOT)
    edges.extend(mobile_storage_dependencies.scan(ROOT))
    edges.extend(local_storage_dependencies.scan(ROOT))

    class LocatedLoader(yaml.SafeLoader):
        def construct_mapping(self, node, deep=False):
            mapping = super().construct_mapping(node, deep)
            if "permissible_values" in mapping:
                values = next(v for k, v in node.value if k.value == "permissible_values")
                mapping["_lines"] = {k.value: k.start_mark.line + 1 for k, _ in values.value}
            return mapping

    schema = yaml.load(SCHEMA_PATH.read_text(), Loader=LocatedLoader)
    paths = yaml.safe_load(OPENAPI_PATH.read_text())["paths"]
    # Keep declared delivery routes distinct from observed code reads and writes.
    for platform, enum in COLLECTION_PLATFORMS.items():
        for source in collection_sources(schema, platform):
            if not source["uploadPath"]:
                continue
            operation = paths[source["uploadPath"]]["post"]["operationId"]
            # A shared endpoint accepts multiple kinds of payload. Keep each path with its own table.
            route = f"{operation} ({source['id']})"
            table = source["table"]
            mode = ", ".join(source[SOURCE_MEMBERSHIP[platform][0]])
            site = {"section": "Delivery contracts", "file": SCHEMA_PATH.relative_to(ROOT).as_posix(),
                    "line": schema["enums"][enum]["_lines"][source["id"]], "when": f"{platform} {mode} · {source['id']}"}
            edges.append({**site, "from": source["id"], "to": route, "kind": "route",
                          "effect": "POST " + source["uploadPath"]})
            edges.append({**site, "from": route, "to": table, "kind": "route", "effect": source["rows"]})
            if source["exportType"]:
                edges.append({**site, "from": table, "to": "export:" + source["exportType"],
                              "kind": "export", "effect": source["label"]})
    return edges


def storage_graph(schema: dict, paths: dict) -> dict[Path, str]:
    """Keep the upload inventory separate from the reviewed behavior of a running build."""
    models = json.loads(PAYLOAD_FIXTURE_REGISTRY.read_text())["families"]
    families = {entry["family"]: entry for entry in models}
    if len(families) != len(models):
        raise ValueError("Duplicate fixture family")
    sources = all_collection_sources(schema)
    codes = storage_entries(schema, ("UploadFamily",))
    owners = {}
    for path in sorted(STORAGE_SERVER.rglob("*.kt")):
        for match in re.finditer(r"^(?:public |internal |open )*class (\w+)\b", path.read_text(), re.M):
            owners.setdefault(match[1], []).append(path)
    lines = ["# Chronicle storage delivery contracts", "",
             "Run `python3 scripts/generate-chronicle-contracts.py --serve` and open the printed address for current dependencies.",
             "These are declared routes and fixtures. See the [acceptance inventory](../handoff/storage-acceptance.tsv) for separate checks.", ""]
    lines += ["", "## Delivery paths", "",
              "For physical columns, see the [decision inventory](../../chronicle-server/src/test/docker/storage/proposed-columns.tsv) and [PostgreSQL checks](../../chronicle-server/src/test/docker/storage/compare-columns.sql).", "",
              f"{len(sources)} source definitions · {len(codes)} family codes · {len(models)} families with registered fixtures.",
              "A shared table can have multiple contributing sources. Enrollment has its own device record. The sensor receipt path below is the JSON route.",
              "", "| Code and family | Collection sources | API operation | Server owner | Table | Export | Fixtures |",
              "|---|---|---|---|---|---|---|"]
    covered = set()
    for code, family, _ in codes:
        fixture = families.get(family)
        if not fixture or not fixture["fixtureFiles"]:
            raise ValueError(f"Unmapped upload family {family}")
        table, handler = fixture["backendTable"], fixture["backendHandler"]
        for name in fixture["fixtureFiles"]:
            if not (ROOT / "chronicle-models" / name).is_file():
                raise ValueError(f"Missing fixture {name}")
        # A route the contract defines before the server lane builds its handler names the class it will add.
        pending = fixture.get("handlerPending") is True
        if pending and owners.get(handler):
            raise ValueError(f"{handler} exists; remove handlerPending from {family}")
        if not pending and len(owners.get(handler, [])) != 1:
            raise ValueError(f"Missing or ambiguous upload handler {handler}")
        if family in OPERATIONAL_UPLOADS:
            endpoint, schema, source, expected_table = OPERATIONAL_UPLOADS[family]
            operation = paths[MOBILE_ROUTE + endpoint]["post"]
            payload = operation["requestBody"]["content"]["application/json"]["schema"]
            if (fixture["collectionSource"] is not None or table != expected_table
                    or payload.get("$ref") != "#/components/schemas/" + schema):
                raise ValueError(f"{family} diagnostic route or storage mismatch")
            names, operations, exports = [source], [operation["operationId"]], []
        else:
            by_table = [x for x in sources if x["table"] == table]
            names = sorted(x["id"] for x in by_table)
            if (not names and family != "ios-device") or (fixture["collectionSource"] and fixture["collectionSource"] not in names):
                raise ValueError(f"Upload source/table mismatch for {family}")
            covered.update(names)
            operations = sorted({paths[x["uploadPath"]]["post"]["operationId"] for x in by_table})
            exports = sorted({x["exportType"] for x in by_table})
        count = len(fixture["fixtureFiles"])
        lines.append(f"| {code} {family} | {', '.join(names) or 'Device enrollment'} | {', '.join(operations) or 'Enrollment'} "
                     + (f"| {handler} (not built yet) " if pending else
                        f"| [{handler}](../../{owners[handler][0].relative_to(ROOT)}) ")
                     + f"| {table} | {', '.join(exports) or '—'} | {count} |")
    unmapped = [x["id"] for x in sources if x["uploadPath"] and x["id"] not in covered]
    if unmapped:
        raise ValueError(f"Upload sources without a storage path: {unmapped}")
    lines += ["", "## Sources without an upload route", ""]
    lines += [f"- {x['id']} ({'active' if x['active'] else 'inactive'})" for x in sources if not x["uploadPath"]]
    return {ROOT / "docs/generated/storage-state-graph.md": "\n".join(lines) + "\n"}


def all_outputs(schema: dict) -> dict[Path, str]:
    day_fixture = {ROOT / "chronicle-server/src/test/resources/exact-day-study-limits.json": WEB_DAY_FIXTURE.read_text()}
    day_fixture[ROOT / "chronicle-server/src/test/resources/string-length-cases.json"] = STRING_LENGTH_CASES.read_text()
    api_document = yaml.safe_load(OPENAPI_PATH.read_text())
    api_schemas = {ROOT / "chronicle-server/src/test/resources/openapi-schemas.json": json.dumps({
        "_comment": "Generated from chronicle-api/chronicle.yaml by the root contract generator.",
        "schemas": api_document["components"]["schemas"],
        "paths": api_document["paths"],
    }, indent=2) + "\n"}
    web_goldens = {ROOT / "chronicle-server/src/test/resources/web-golden" / path.name:
                   json.dumps({"_comment": f"Generated from {path.relative_to(ROOT)} by the root contract generator.",
                               **json.loads(path.read_text())}, indent=2) + "\n" for path in WEB_BACKEND_GOLDENS}
    pool = schema["bootstrap_pool"]
    bootstrap_pools = {profile: {key: value for key, value in pool.items() if key != "connectionTimeout"}
                      | {"connectionTimeout": timeout} for profile, timeout in pool["connectionTimeout"].items()}
    pool_output = {ROOT / "chronicle-server/src/main/resources/bootstrap-pools.json":
                   json.dumps(bootstrap_pools, indent=2) + "\n"}
    form_windows = {ROOT / path: FORM_WINDOW_FIXTURE.read_text() for path in (
        "chronicle-server/src/test/resources/participant-form-windows.json",
        "chronicle-web/src/modern/generated/participant-form-windows.json",
    )}
    return storage_graph(schema, api_document["paths"]) | expected_outputs(schema) | storage_outputs(schema) | upload_limit_outputs(schema) | study_enum_outputs(schema) | web_policy_outputs(schema) | consent_policy_outputs(schema) | collection_source_outputs(schema) | collection_default_outputs(schema) | api_constraint_outputs(schema) | form_windows | pool_output | web_goldens | api_schemas | day_fixture | restore_checkpoint_outputs() | research_export_outputs(schema) | time_use_diary_export_outputs(schema)


def check_outputs(outputs: dict[Path, str]) -> int:
    failed = False
    for path, expected in outputs.items():
        actual = path.read_text(encoding="utf-8") if path.exists() else ""
        if actual != expected:
            failed = True
            print(f"{path.relative_to(ROOT)} is stale", file=sys.stderr)
            diff = difflib.unified_diff(
                actual.splitlines(),
                expected.splitlines(),
                fromfile=str(path.relative_to(ROOT)),
                tofile=f"{path.relative_to(ROOT)} (expected)",
                lineterm="",
            )
            for line in diff:
                print(line, file=sys.stderr)
    return 1 if failed else 0


def write_outputs(outputs: dict[Path, str]) -> None:
    for path, content in outputs.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        print(f"wrote {path.relative_to(ROOT)}")


def fresh_schema_output(schema: dict) -> str:
    """Rewrite only schema-owned CHECK constraints in the hand-owned migration."""
    lines = FRESH_SCHEMA_PATH.read_text().splitlines(keepends=True)
    version = 8  # V1 is published. Only the PG19 schema accepts newer reconciliation receipts.
    pattern = "^" + schema["constants"]["PARTICIPANT_ID_PATTERN"]["value"] + "$"
    quoted_pattern = pattern.replace("'", "''")
    producer = yaml.safe_load(OPENAPI_PATH.read_text())["components"]["schemas"]["BatterySample"]["properties"]["producerVersion"]
    producer_pattern = producer["pattern"].replace("'", "''").replace("\\", "' || chr(92) || '")
    upload_types = ", ".join("'" + value.replace("'", "''") + "'" for value, _ in enum_values(schema, "UploadType"))
    constraints = {
        RESTORE_RECEIPT_VERSION_PREFIX: f"{RESTORE_RECEIPT_VERSION_PREFIX}{version})),\n",
        "ALTER TABLE public.study_participants ADD CONSTRAINT study_participants_participant_id_format ":
            "ALTER TABLE public.study_participants ADD CONSTRAINT study_participants_participant_id_format "
            f"CHECK (participant_id ~ '{quoted_pattern}');\n",
        "ALTER TABLE public.upload_buffer ADD CONSTRAINT upload_buffer_upload_type_check ":
            "ALTER TABLE public.upload_buffer ADD CONSTRAINT upload_buffer_upload_type_check "
            f"CHECK (upload_type IN ({upload_types}));\n",
        "ALTER TABLE public.battery_telemetry ADD CONSTRAINT battery_telemetry_producer_version_check ":
            "ALTER TABLE public.battery_telemetry ADD CONSTRAINT battery_telemetry_producer_version_check "
            f"CHECK (producer_version IS NULL OR (char_length(producer_version) <= {producer['maxLength']} "
            f"AND producer_version ~ ('{producer_pattern}')));\n",
    }
    for prefix, replacement in constraints.items():
        if sum(line.startswith(prefix) for line in lines) != 1:
            raise ValueError(f"Expected exactly one generated constraint: {prefix}")
        lines = [replacement if line.startswith(prefix) else line for line in lines]
    return "".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check", action="store_true", help="scan storage and check generated contracts")
    action.add_argument("--serve", action="store_true", help="open a local working-tree graph endpoint")
    action.add_argument("--graph", metavar="NODE", nargs="?", const="", help="print current edges, optionally at an exact node")
    parser.add_argument("--direction", choices=("both", "upstream", "downstream"), default="both")
    parser.add_argument("--transitive", action="store_true", help="follow all reachable nodes in each requested direction")
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()
    if args.serve:
        explorer.serve(ROOT, args.port, current_graph)
        return 0
    edges = current_graph()
    if args.graph is not None:
        print(json.dumps(explorer.query(edges, args.graph, args.direction, args.transitive), ensure_ascii=False))
        return 0
    unresolved = [e for e in edges if e["kind"] == "unresolved"]
    locations = {(e["file"], e["line"]) for e in unresolved if e.get("line")}
    runtime = [e for e in edges if e.get("runtime")]
    dynamic_sites = {(e["file"], e["line"]) for e in runtime}
    uncertain = sum(1 for e in edges if e["kind"] == "unresolved" or e.get("runtime"))
    print(f"Storage scan: {len(edges)} edges, {uncertain} relationships with uncertain targets, "
          f"{len(unresolved)} unresolved across {len(locations)} source lines, "
          f"{len(runtime)} runtime selectors across {len(dynamic_sites)} source lines")
    schema = load_schema()
    outputs = all_outputs(schema)
    outputs[FRESH_SCHEMA_PATH] = fresh_schema_output(schema)
    if args.check:
        return check_outputs(outputs)
    write_outputs(outputs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
