"""只从当前区域构造设备快照。每次调用前重新读取可见性。"""
import hashlib
import re
import json
from pathlib import Path
from dataclasses import dataclass
from configuration import DEVICES, PERMISSIONS, IDS, Invalid

CONFIG = Path(PERMISSIONS["ha_config"])
AREA = PERMISSIONS["area_id"]
NAMES = DEVICES["models"]
SCOPE_ERROR = "无法核对家里权限，请检查区域和 HA-MCP 实体可见性。"
UNAVAILABLE = "这个实体不在家里的可用范围内。"


def clean(s):
    return re.sub(r"[^\w\u4e00-\u9fff .、%℃°/-]", "", str(s or "")).strip()[:56]


@dataclass(frozen=True)
class Entry:
    eid: str
    owner: str
    unique: str
    parent: str
    name: str
    unit: str
    caps: dict
    features: int

    @property
    def domain(self):
        return self.eid.split(".")[0]

    @property
    def title(self):
        if self.name.startswith(self.parent + " "):
            return self.name
        if self.name in ("开关 开关", "灯", "音箱") or not self.name or self.name == self.parent:
            return self.parent
        return self.parent + " " + self.name

    def ident(self):
        return hashlib.sha256(repr((self.eid, self.owner, self.unique, self.title)).encode()).hexdigest()

    def key(self):
        return next((k for k, v in IDS.items() if v == self.eid), "e" + self.ident()[:10])


def catalog():
    # Independent checks on every request, even when HA-MCP already enforces visibility.

    def load(kind, key):
        return json.loads((CONFIG / ".storage" / ("core." + kind + "_registry")).read_bytes())["data"][key]
    try:
        vis = json.loads((CONFIG / ".ha_mcp/entity_visibility.json").read_bytes())
        if (vis.get("enabled") is not True or vis.get("enforce") is not True
                or AREA not in vis.get("allow_areas", []) or AREA in vis.get("exclude_areas", [])
                or not any(a["id"] == AREA and a["name"] == PERMISSIONS["area_name"] for a in load("area", "areas"))):
            raise Invalid(SCOPE_ERROR)
        devices = {d["id"]: d for d in load("device", "devices")}
        result = {}
        excluded = set(vis.get("exclude_labels", []))
        for row in load("entity", "entities"):
            d = devices.get(row.get("device_id"))
            if not d or d.get("disabled_by") or row.get("disabled_by"):
                continue
            if (row.get("area_id") or d.get("area_id")) != AREA or d.get("area_id") not in (AREA, None):
                continue
            eid = row["entity_id"]
            if (row.get("entity_category") in PERMISSIONS["excluded_categories"] or
                eid in PERMISSIONS["deny_entities"] or row.get("entity_category") in vis.get("exclude_categories", []) or
                row.get("hidden_by") and vis.get("exclude_hidden") or eid in vis.get("deny_entity_ids", []) or
                excluded.intersection((row.get("labels") or []) + (d.get("labels") or [])) or
                not re.fullmatch(r"[a-z0-9_]+\.[a-z0-9_]+", eid) or
                row.get("platform") == "ha_mcp_tools" or d.get("model") == "ha-mcp (in-process server)"):
                continue
            parent = clean(d.get("name_by_user") or NAMES.get(d.get("model")) or d.get("name") or d.get("model") or "设备")
            name = clean(row.get("name") or row.get("original_name") or eid.split(".")[0])
            e = Entry(eid, d["id"], str(row.get("unique_id") or ""), parent, name,
                    str(row.get("unit_of_measurement") or ""), row.get("capabilities") or {},
                    int(row.get("supported_features") or 0))
            key = e.key()
            if key in IDS and NAMES.get(d.get("model")) != DEVICES["roles"][key]:
                continue
            if key in result:
                raise Invalid(SCOPE_ERROR)
            result[key] = e
        if not result:
            raise Invalid(SCOPE_ERROR)
        return result
    except (OSError, ValueError, AttributeError, KeyError, TypeError) as exc:
        raise Invalid(SCOPE_ERROR) from exc
