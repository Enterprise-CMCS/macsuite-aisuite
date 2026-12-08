"""Per-environment properties.<env>.ini and per-contract resolution without AWS/logging deps."""

import configparser
import os
import re

_CONTRACT_SECTION_PREFIX = "contract:"
# A manifest table may start with a digit (UUID request keys), so table names are always quoted in SQL.
_EMBEDDINGS_TABLE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_]*$")

# Shared reference material (42 CFR Part 438, the CMS State Guide, ...) that
# search should consult alongside whichever contract is active, not instead
# of it. Unlike the per-state sections this one is never the active contract
# except while it is being ingested.
COMMON_CONTRACT_SECTION = "contract:common_cms_regs"

ENVIRONMENTS = ("dev", "qa", "uat", "prod")
DEFAULT_ENVIRONMENT = "dev"


def environment_config_file(app_env=None):
    """properties.<env>.ini for APP_ENV (dev, qa, uat or prod); dev when APP_ENV is unset."""
    if app_env is None:
        app_env = os.getenv("APP_ENV")
    env = (app_env or DEFAULT_ENVIRONMENT).strip().lower()
    if env not in ENVIRONMENTS:
        raise ValueError(f"APP_ENV must be one of {', '.join(ENVIRONMENTS)}, got '{app_env}'.")
    return f"properties.{env}.ini"


def resolve_config_path(config_file=None, *, ai_prop_file=None, utils_dir=None):
    """AIPropFile wins, then an explicit config_file, then the file for APP_ENV."""
    if ai_prop_file is None:
        ai_prop_file = os.getenv("AIPropFile")
    if ai_prop_file:
        config_file = ai_prop_file.strip()
    if not config_file:
        config_file = environment_config_file()
    if os.path.isabs(config_file):
        return config_file
    base = utils_dir or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, config_file)


def load_config(config_path):
    if not os.path.exists(config_path):
        raise FileNotFoundError(f"Configuration file '{config_path}' not found.")
    config = configparser.ConfigParser()
    config.read(config_path)
    return config


def contract_sections(config):
    return [
        section
        for section in config.sections()
        if section.startswith(_CONTRACT_SECTION_PREFIX)
    ]


def resolve_active_contract_section(config):
    sections = contract_sections(config)
    if not sections:
        return None

    active_sections = [
        section
        for section in sections
        if config.getboolean(section, "active", fallback=False)
    ]
    if len(active_sections) == 0:
        state_sections = [s for s in sections if s != COMMON_CONTRACT_SECTION]
        if not state_sections:
            return None
        raise ValueError(
            "No active contract section: set active = true on exactly one "
            f"[contract:…] section (found: {sections})."
        )
    if len(active_sections) > 1:
        raise ValueError(
            "Multiple active contract sections "
            f"{active_sections}; only one may have active = true."
        )
    return active_sections[0]


def normalize_s3_prefix(prefix):
    if prefix is None:
        return None
    cleaned = str(prefix).strip().strip("/")
    return f"{cleaned}/" if cleaned else None


def validate_embeddings_table_name(table_name):
    if not table_name or not _EMBEDDINGS_TABLE_NAME_RE.fullmatch(table_name):
        raise ValueError(
            f"Invalid embeddings_table_name '{table_name}': "
            "must match ^[a-z0-9][a-z0-9_]*$."
        )
    return table_name


def get_config_property(config, str_property_name, *, default=None, raise_if_missing=True):
    active_section = resolve_active_contract_section(config)
    if active_section is not None and config.has_option(active_section, str_property_name):
        return config.get(active_section, str_property_name)
    if config.has_option("default", str_property_name):
        return config.get("default", str_property_name)
    if not raise_if_missing:
        return default
    raise KeyError(str_property_name)


def common_input_prefix(config, section=COMMON_CONTRACT_SECTION):
    """The S3 prefix for shared common-table documents, normalized with a trailing slash."""
    if config.has_section(section) and config.has_option(section, "input_prefix"):
        prefix = normalize_s3_prefix(config.get(section, "input_prefix"))
        if prefix:
            return prefix
    if config.has_option("default", "common_input_prefix"):
        return normalize_s3_prefix(config.get("default", "common_input_prefix"))
    return None


def common_embeddings_table_name(config, section=COMMON_CONTRACT_SECTION):
    """The shared-knowledge-base table name, or None if that section isn't configured.

    Read directly off `section` (or `[default] common_embeddings_table_name`) rather than
    through active-contract resolution, since this table is fixed and consulted across
    every state contract review.
    """
    if config.has_section(section) and config.has_option(section, "embeddings_table_name"):
        raw = config.get(section, "embeddings_table_name").strip()
        if raw:
            return validate_embeddings_table_name(raw)
    if config.has_option("default", "common_embeddings_table_name"):
        raw = config.get("default", "common_embeddings_table_name").strip()
        if raw:
            return validate_embeddings_table_name(raw)
    return None

def list_embeddings_table_names_from_config(config):
    names = []
    for section in contract_sections(config):
        if not config.has_option(section, "embeddings_table_name"):
            continue
        name = validate_embeddings_table_name(
            config.get(section, "embeddings_table_name").strip()
        )
        if name not in names:
            names.append(name)
    if not names:
        default_name = get_config_property(
            config,
            "embeddings_table_name",
            default="embeddings",
            raise_if_missing=False,
        ) or "embeddings"
        names.append(validate_embeddings_table_name(default_name.strip()))
    return names
