"""Innstillinger fra miljøvariabler (se Konfigurasjon i SPEC.md)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _bool(verdi: str) -> bool:
    return verdi.strip().lower() in ("1", "true", "ja", "yes", "on")


@dataclass
class Config:
    mcp_token: str = ""
    port: int = 8765
    data_dir: str = "/data"
    config_dir: str = "/config"
    win_prefix: str = "B:\\;Z:\\"  # den første brukes i svarene, resten godtas i gamle filer
    unc_prefix: str = "\\\\192.168.1.215\\blender"
    ollama_url: str = ""
    ntfy_url: str = ""
    pc_token: str = ""  # egen nøkkel for PC-en. Tom = PC-en brukes ikke
    pc_stengt: str = "19:00-23:00"  # da tar PC-en bare jobber som er bestilt til den
    max_job_hours: float = 12
    max_frame_minutes: float = 60
    min_free_gb: float = 50
    min_free_vram_gb: float = 6
    vram_wait_minutes: float = 6  # Ollama slipper minnet etter fem minutter
    allow_cpu: bool = False
    max_build_minutes: float = 120
    max_build_gb: float = 24  # per jobb
    max_build_total_gb: float = 28  # alle bygge-jobbene til sammen
    build_jobs: int = 2  # så mange bygge-jobber samtidig, i ulike prosjekter
    max_build_ut_gb: float = 20
    bytte_dir: str = ""  # tom = <config_dir>/bygg. Byggecontaineren har den på /bytte
    bygg_uten_sperre: bool = False  # bare til feilsøking: skriptene når da alt containeren når
    blender_bin: str = "blender"
    app_dir: str = field(default_factory=lambda: os.path.dirname(os.path.abspath(__file__)))

    @property
    def ko_db(self) -> str:
        return os.path.join(self.config_dir, "ko.db")

    @property
    def render_dir(self) -> str:
        return os.path.join(self.data_dir, "render")

    @property
    def bygg_db(self) -> str:
        return os.path.join(self.config_dir, "bygg.db")

    @property
    def bygg_dir(self) -> str:
        return os.path.join(self.render_dir, "bygg")

    @property
    def bytte_inn(self) -> str:
        return os.path.join(self.bytte_dir or os.path.join(self.config_dir, "bygg"), "inn")

    @property
    def bytte_ut(self) -> str:
        return os.path.join(self.bytte_dir or os.path.join(self.config_dir, "bygg"), "ut")

    @property
    def prosjekter_dir(self) -> str:
        return os.path.join(self.data_dir, "prosjekter")

    @classmethod
    def fra_miljo(cls, miljo: dict[str, str] | None = None) -> "Config":
        m = os.environ if miljo is None else miljo
        c = cls()
        c.mcp_token = m.get("MCP_TOKEN", "").strip()
        c.port = int(m.get("PORT", c.port))
        c.data_dir = m.get("DATA_DIR", c.data_dir)
        c.config_dir = m.get("CONFIG_DIR", c.config_dir)
        c.win_prefix = m.get("WIN_PREFIX", c.win_prefix)
        c.unc_prefix = m.get("UNC_PREFIX", c.unc_prefix)
        c.ollama_url = m.get("OLLAMA_URL", "").strip().rstrip("/")
        c.ntfy_url = m.get("NTFY_URL", "").strip()
        c.pc_token = m.get("PC_TOKEN", "").strip()
        c.pc_stengt = m.get("PC_STENGT", c.pc_stengt).strip()
        c.max_job_hours = float(m.get("MAX_JOB_HOURS", c.max_job_hours))
        c.max_frame_minutes = float(m.get("MAX_FRAME_MINUTES", c.max_frame_minutes))
        c.min_free_gb = float(m.get("MIN_FREE_GB", c.min_free_gb))
        c.min_free_vram_gb = float(m.get("MIN_FREE_VRAM_GB", c.min_free_vram_gb))
        c.vram_wait_minutes = float(m.get("VRAM_WAIT_MINUTES", c.vram_wait_minutes))
        c.allow_cpu = _bool(m.get("ALLOW_CPU", "false"))
        c.max_build_minutes = float(m.get("MAX_BUILD_MINUTES", c.max_build_minutes))
        c.max_build_gb = float(m.get("MAX_BUILD_GB", c.max_build_gb))
        c.max_build_total_gb = float(m.get("MAX_BUILD_TOTAL_GB", c.max_build_total_gb))
        c.build_jobs = max(1, int(m.get("BUILD_JOBS", c.build_jobs)))
        c.max_build_ut_gb = float(m.get("MAX_BUILD_UT_GB", c.max_build_ut_gb))
        c.bytte_dir = m.get("BYTTE_DIR", c.bytte_dir)
        c.bygg_uten_sperre = _bool(m.get("BYGG_UTEN_SPERRE", "false"))
        c.blender_bin = m.get("BLENDER_BIN", c.blender_bin)
        return c
