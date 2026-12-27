"""Small synthetic registry. Tests never need a running speaker, HA or cloud API."""
from pathlib import Path
import json
import tempfile
from unittest.mock import patch
from configuration import IDS, PERMISSIONS
from tools import discovery


class Fixtures:
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        root = Path(folder.name)
        patcher = patch.object(discovery, "CONFIG", root)
        patcher.start()
        cls.addClassCleanup(patcher.stop)
        (root / ".ha_mcp").mkdir()
        (root / ".storage").mkdir()
        (root / ".ha_mcp/entity_visibility.json").write_text(json.dumps(
            dict(enabled=True, enforce=True, allow_areas=[discovery.AREA])))
        devices = []
        rows = []
        def add(parent, eid, name, unit="", flags=0, **caps):
            model = next(k for k, v in discovery.NAMES.items() if v == parent)
            if not any(d["id"] == model for d in devices):
                devices.append(dict(id=model, model=model, area_id=discovery.AREA))
            rows.append(dict(entity_id=eid, original_name=name, device_id=model,
                             unit_of_measurement=unit, supported_features=flags, capabilities=caps))
        add("空调", IDS["ac"], "空调", hvac_modes=["cool", "heat", "dry", "fan_only"],
            fan_modes=["三档"], min_temp=16, max_temp=31, target_temp_step=.5)
        add("空调", "sensor.air_humidity", "增强 室内湿度推算值", "%")
        add("风扇", IDS["fan"], "风扇", flags=59, preset_modes=["直吹风", "自然风"])
        add("挂灯", IDS["lamp"], "灯", supported_color_modes=["color_temp"], min_color_temp_kelvin=2700, max_color_temp_kelvin=6500)
        add("热水器插座", "switch.socket", "开关 开关")
        add("智能音箱", "media_player.test", "音箱", flags=17469)
        add("智能音箱", "notify.test", "智能音箱 执行文本指令")
        add("空气净化器", "switch.example_air_power", "空气净化器 开关")
        add("空气净化器", "sensor.air_temp", "环境参数 温度", "°C")
        add("空气净化器", "sensor.humidity", "环境参数 湿度", "%")
        add("空气净化器", "select.air", "空气净化器 模式", options=["自动", "睡眠"])
        for port in ("C1", "C2口", "C3口", "A口", "C1口安心充"):
            add("充电站", "switch.charger" + str(len(rows)), "Charger " + port + "开关")
        add("路由器", "sensor.download", "路由器 下载速度")
        add("路由器", "sensor.upload", "路由器 上传速度")
        add("路由器", "sensor.connected_device_number", "路由器 连接设备数")
        for key, field, values in [("area", "areas", [dict(id=discovery.AREA, name=PERMISSIONS["area_name"])]),
                                 ("device", "devices", devices), ("entity", "entities", rows)]:
            (root / ".storage" / ("core." + key + "_registry")).write_text(json.dumps({"data": {field: values}}))
