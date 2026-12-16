"""Helpers for FreeRouting-based Specctra workflows."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import structlog

from ..config import get_config
from ..discovery import get_cli_capabilities

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class FreeRoutingResult:
    """Normalized outcome of a FreeRouting autoroute run."""

    mode: str
    command: tuple[str, ...]
    input_dsn: Path
    output_ses: Path
    returncode: int
    stdout: str
    stderr: str
    routed_pct: float
    total_nets: int
    unrouted_nets: list[str]
    pass_count: int
    wall_seconds: float
    stdout_tail: str
    ses_path: Path


def _sanitize_text(text: str) -> str:
    cfg = get_config()
    sanitized = text.replace(str(cfg.kicad_cli), "kicad-cli")
    if cfg.freerouting_jar is not None:
        sanitized = sanitized.replace(str(cfg.freerouting_jar), "<freerouting-jar>")
    if cfg.project_dir is not None:
        sanitized = sanitized.replace(str(cfg.project_dir), "<project>")
    return sanitized.strip()


def _common_parent(paths: list[Path]) -> Path:
    return Path(os.path.commonpath([str(path.resolve()) for path in paths]))


def _container_relpath(base: Path, target: Path) -> str:
    return target.resolve().relative_to(base.resolve()).as_posix()


def _tail(text: str, limit: int = 4096) -> str:
    return text[-limit:]


def _coerce_process_output(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _count_dsn_nets(dsn_path: Path) -> int:
    try:
        content = dsn_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return 0
    return len(re.findall(r"\(\s*net\b", content, flags=re.IGNORECASE))


def _parse_unrouted_nets(text: str) -> list[str]:
    names: list[str] = []
    for match in re.finditer(
        r"(?:unrouted|failed)\s+(?:net|connection)\s+['\"]?([A-Za-z0-9_.$:+/-]+)",
        text,
        flags=re.IGNORECASE,
    ):
        name = match.group(1)
        if name not in names:
            names.append(name)
    return names


def _parse_pass_count(text: str) -> int:
    passes = [
        int(match.group(1))
        for match in re.finditer(r"\bpass(?:es)?\s*[:#]?\s*(\d+)", text, flags=re.IGNORECASE)
    ]
    return max(passes) if passes else 0


def _parse_routed_pct(text: str, total_nets: int, unrouted_nets: list[str], ses_ok: bool) -> float:
    pct_match = re.search(r"(\d+(?:\.\d+)?)\s*%\s*(?:routed|completed)", text, re.IGNORECASE)
    if pct_match is not None:
        return round(float(pct_match.group(1)), 2)
    if total_nets > 0 and unrouted_nets:
        return round(((total_nets - len(unrouted_nets)) / total_nets) * 100.0, 2)
    return 100.0 if ses_ok else 0.0


def _docker_available(executable: str) -> bool:
    return shutil.which(executable) is not None


# Centralized so the same tag appears in error messages, default config, and
# docs. Bump this when freerouting ships a CLI-compatible tag we've verified.
RECOMMENDED_V1_IMAGE = "ghcr.io/freerouting/freerouting:1.9.0"

_IMAGE_TAG_VERSION_RE = re.compile(r":v?(\d+)(?:\.|$)")


def _freerouting_image_major_version(image: str) -> int | None:
    """Parse the major version from a freerouting docker image reference.

    Returns ``None`` for ambiguous tags (``latest``, ``nightly``, no tag,
    SHA digests). Returns the integer major for tags like ``2.1.0``,
    ``v1.9.0``, or ``2`` so callers can decide whether the running CLI
    contract is compatible.

    Why we care: freerouting v2.x changed the docker image entrypoint
    from a CLI runner to an HTTP API server, so the ``-de`` / ``-do`` /
    ``-mp`` argv we build below no longer reach the routing engine. The
    user-visible failure is opaque ("server started, no routing"), so
    we surface a clear error before launching the container.
    """
    match = _IMAGE_TAG_VERSION_RE.search(image)
    if match is None:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


class FreeRoutingRunner:
    """Run FreeRouting against project-provided Specctra files."""

    def __init__(
        self,
        *,
        docker_image: str | None = None,
        docker_executable: str | None = None,
        java_executable: str | None = None,
    ) -> None:
        cfg = get_config()
        self._docker_image = docker_image or cfg.freerouting_image
        self._docker_executable = docker_executable or cfg.docker_executable
        self._java_executable = java_executable or cfg.java_executable

    def export_dsn(self, pcb_path: Path, dsn_path: Path) -> Path:
        """Stage an existing DSN file for FreeRouting or explain the missing export path."""
        cfg = get_config()
        target = cfg.resolve_within_project(dsn_path)
        target.parent.mkdir(parents=True, exist_ok=True)

        caps = get_cli_capabilities(cfg.kicad_cli)
        if target.exists() and not caps.supports_specctra_export:
            return target
        if caps.supports_specctra_export:
            done = subprocess.run(  # noqa: S603 - fixed argv
                [str(cfg.kicad_cli), "pcb", "export", "specctra", "-o", str(target), str(pcb_path)],
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            if done.returncode != 0 or not target.exists():
                detail = (done.stderr or done.stdout).strip().splitlines()[-1:] or ["no output"]
                raise RuntimeError(f"kicad-cli could not export the DSN: {detail[0]}")
            return target

        candidates = [
            pcb_path.with_suffix(".dsn"),
            cfg.project_root / "routing" / f"{pcb_path.stem}.dsn",
            cfg.project_root / "output" / "routing" / f"{pcb_path.stem}.dsn",
        ]
        for candidate in candidates:
            if not candidate.exists():
                continue
            if candidate.resolve() != target.resolve():
                shutil.copy2(candidate, target)
            return target

        raise RuntimeError(
            "The detected KiCad CLI does not provide headless Specctra DSN export on this "
            f"machine ({cfg.kicad_cli}). Export a .dsn file from KiCad's PCB Editor and place "
            f"it at {target} or next to {pcb_path.name}."
        )

    def run_freerouting(
        self,
        dsn_path: Path,
        ses_path: Path,
        *,
        max_passes: int = 100,
        thread_count: int = 4,
        use_docker: bool = True,
        freerouting_jar_path: Path | None = None,
        net_classes_to_ignore: list[str] | None = None,
        exclude_nets: list[str] | None = None,
        drc_report_path: Path | None = None,
        timeout: float | None = None,
    ) -> FreeRoutingResult:
        """Run FreeRouting via Docker or a local JAR and return the normalized result."""
        cfg = get_config()
        if not dsn_path.exists():
            raise FileNotFoundError(f"Specctra DSN input was not found: {dsn_path}")

        output = ses_path.resolve()
        output.parent.mkdir(parents=True, exist_ok=True)
        ignored = [*(net_classes_to_ignore or []), *(exclude_nets or [])]
        ignore_arg = ",".join(dict.fromkeys(ignored))
        drc_output = drc_report_path.resolve() if drc_report_path is not None else None
        if drc_output is not None:
            drc_output.parent.mkdir(parents=True, exist_ok=True)

        selected_docker = use_docker
        jar_path = freerouting_jar_path or cfg.freerouting_jar
        if selected_docker and not _docker_available(self._docker_executable):
            if jar_path is None:
                raise RuntimeError(
                    "Docker was requested for FreeRouting but was not found, and no "
                    "FreeRouting JAR fallback is configured. Install Docker or set "
                    "KICAD_MCP_FREEROUTING_JAR."
                )
            selected_docker = False

        if selected_docker:
            major = _freerouting_image_major_version(self._docker_image)
            if major is not None and major >= 2:
                if jar_path is not None:
                    # Configured JAR is the documented v2 workaround — fall
                    # through to the java path transparently rather than
                    # raise. Same shape as the docker-not-found fallback
                    # above.
                    selected_docker = False
                else:
                    raise RuntimeError(
                        f"FreeRouting docker image '{self._docker_image}' "
                        f"looks like v{major}.x, which ships an HTTP API "
                        "server entrypoint instead of the CLI runner the "
                        "current integration expects (-de / -do / -mp argv). "
                        "Workarounds:\n"
                        "  - Pin to a v1.x image, e.g. set "
                        f"KICAD_MCP_FREEROUTING_IMAGE={RECOMMENDED_V1_IMAGE}\n"
                        "  - Configure a local JAR: set "
                        "KICAD_MCP_FREEROUTING_JAR=/path/to/freerouting.jar "
                        "and rerun (the runner will then bypass docker for "
                        "v2.x images).\n"
                        "Tracking issue: freerouting v2 entrypoint mismatch "
                        "(CLI vs HTTP server)."
                    )

        if selected_docker:
            mount_paths = [dsn_path, output]
            if drc_output is not None:
                mount_paths.append(drc_output)
            mount_root = _common_parent(mount_paths)
            dsn_arg = _container_relpath(mount_root, dsn_path)
            ses_arg = _container_relpath(mount_root, output)
            drc_arg = _container_relpath(mount_root, drc_output) if drc_output is not None else None
            command = [
                self._docker_executable,
                "run",
                "--rm",
                "-v",
                f"{mount_root}:/work",
                "-w",
                "/work",
                self._docker_image,
                "-de",
                dsn_arg,
                "-do",
                ses_arg,
                "-mp",
                str(max_passes),
                "-mt",
                str(thread_count),
                f"--router.max_passes={max_passes}",
            ]
            if ignore_arg:
                command.extend(["-inc", ignore_arg])
            if drc_arg is not None:
                command.extend(["-drc", drc_arg])
            mode = "docker"
        else:
            if jar_path is None:
                raise RuntimeError(
                    "FreeRouting JAR path is required when use_docker=False. "
                    "Set KICAD_MCP_FREEROUTING_JAR or pass freerouting_jar_path."
                )
            command = [
                self._java_executable,
                "-jar",
                str(jar_path),
                "-de",
                str(dsn_path.resolve()),
                "-do",
                str(output),
                "-mp",
                str(max_passes),
                "-mt",
                str(thread_count),
                f"--router.max_passes={max_passes}",
            ]
            if ignore_arg:
                command.extend(["-inc", ignore_arg])
            if drc_output is not None:
                command.extend(["-drc", str(drc_output)])
            mode = "jar"

        start_time = time.perf_counter()
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=timeout or cfg.freerouting_timeout_sec,
                check=False,
            )
        except FileNotFoundError as exc:
            missing = self._docker_executable if selected_docker else self._java_executable
            raise RuntimeError(
                f"{missing} was not found. Install the required runtime or switch "
                f"{'use_docker' if selected_docker else 'to Docker mode'}."
            ) from exc
        except subprocess.TimeoutExpired as exc:
            logger.warning(
                "freerouting_timeout",
                timeout_seconds=exc.timeout,
                dsn=dsn_path.name,
                stdout_tail=_tail(_sanitize_text(_coerce_process_output(exc.stdout))),
                stderr_tail=_tail(_sanitize_text(_coerce_process_output(exc.stderr))),
            )
            raise RuntimeError(
                "FreeRouting timed out after "
                f"{exc.timeout} seconds while processing {dsn_path.name}."
            ) from exc
        wall_seconds = time.perf_counter() - start_time

        sanitized_stdout = _sanitize_text(result.stdout)
        sanitized_stderr = _sanitize_text(result.stderr)
        combined_output = f"{sanitized_stdout}\n{sanitized_stderr}"
        total_nets = _count_dsn_nets(dsn_path)
        unrouted_nets = _parse_unrouted_nets(combined_output)
        ses_ok = output.exists() and output.stat().st_size > 0
        routed_pct = _parse_routed_pct(combined_output, total_nets, unrouted_nets, ses_ok)

        return FreeRoutingResult(
            mode=mode,
            command=tuple(str(part) for part in command),
            input_dsn=dsn_path.resolve(),
            output_ses=output,
            returncode=result.returncode,
            stdout=sanitized_stdout,
            stderr=sanitized_stderr,
            routed_pct=routed_pct,
            total_nets=total_nets,
            unrouted_nets=unrouted_nets,
            pass_count=_parse_pass_count(combined_output),
            wall_seconds=round(wall_seconds, 3),
            stdout_tail=_tail(sanitized_stdout),
            ses_path=output,
        )

    def import_ses(self, pcb_path: Path, ses_path: Path) -> Path:
        """Stage a session file for KiCad import and explain the remaining manual step."""
        cfg = get_config()
        if not ses_path.exists():
            raise FileNotFoundError(f"Specctra SES session was not found: {ses_path}")

        staged = cfg.resolve_within_project(cfg.ensure_output_dir("routing") / ses_path.name)
        if staged.resolve() != ses_path.resolve():
            shutil.copy2(ses_path, staged)

        caps = get_cli_capabilities(cfg.kicad_cli)
        if caps.supports_specctra_import:
            logger.warning(
                "specctra_import_detected_but_manual",
                pcb=str(pcb_path),
                ses=str(staged),
            )

        return staged


def _ses_tokens(text: str) -> list[Any]:
    """Parse Specctra text into nested lists of atoms; refuse unbalanced brackets."""
    atoms = re.findall(r'\(|\)|"(?:[^"\\]|\\.)*"|[^\s()]+', text)
    root: list[Any] = []
    stack = [root]
    for atom in atoms:
        if atom == "(":
            fresh: list[Any] = []
            stack[-1].append(fresh)
            stack.append(fresh)
        elif atom == ")":
            if len(stack) == 1:
                raise ValueError("the session file is damaged: unbalanced ')'")
            stack.pop()
        else:
            stack[-1].append(atom[1:-1] if atom.startswith('"') else atom)
    if len(stack) != 1:
        raise ValueError(
            f"the session file is damaged: unbalanced, {len(stack) - 1} '(' never closed"
        )
    return root


def _ses_find(node: list[Any], name: str) -> list[list[Any]]:
    return [child for child in node if isinstance(child, list) and child and child[0] == name]


_SES_UNITS_PER_MM = {"um": 1000.0, "mm": 1.0, "mil": 1000 / 25.4, "inch": 1 / 25.4}


def _ses_via_drill_mm(padstack_id: str) -> float:
    """Drill from a KiCad-made padstack name such as ``Via[0-1]_600:300_um``.

    KiCad's DSN export writes the drill into the name and nowhere else; KiCad's own
    session import reads it back the same way (between the ':' and the last '_').
    """
    match = re.fullmatch(r".*:(\d+(?:\.\d+)?)_um", padstack_id)
    if not match:
        raise ValueError(
            f"via padstack {padstack_id!r} does not say its drill (KiCad names via "
            "padstacks like 'Via[0-1]_600:300_um'); export the DSN with KiCad"
        )
    return float(match.group(1)) / 1000


def parse_ses(text: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read the routed wires and vias out of a Specctra session (.ses) file.

    Returns ``(tracks, vias)`` in board millimetres. Tracks are one entry per
    straight piece: ``net, layer, width, x1, y1, x2, y2``. Vias: ``net, x, y,
    diameter, drill, layers``; the diameter comes from the via's padstack in the
    session's library, the drill from the padstack name, and ``layers`` lists the
    copper layers the padstack has shapes on. Specctra's Y axis points up, KiCad's
    down, so Y is negated.

    Anything that cannot be read exactly (damaged brackets, unknown units, a path
    with a dangling coordinate, a via whose padstack is missing, not round, or does
    not give its drill) raises ``ValueError``, so nothing is built from a guess.
    """
    tree = _ses_tokens(text)
    sessions = _ses_find(tree, "session")
    if not sessions:
        raise ValueError("not a Specctra session file: no (session ...)")
    routes = (_ses_find(sessions[0], "routes") or [[]])[0]
    resolution = (_ses_find(routes, "resolution") or [["resolution", "um", "10"]])[0]
    if len(resolution) < 3 or str(resolution[1]) not in _SES_UNITS_PER_MM:
        raise ValueError(f"unknown session resolution {' '.join(map(str, resolution[1:]))!r}")
    per_mm = _SES_UNITS_PER_MM[str(resolution[1])] * float(resolution[2])
    if per_mm <= 0:
        raise ValueError(f"session resolution must be positive, got {resolution[2]!r}")

    padstacks: dict[str, list[list[Any]]] = {}
    for library in _ses_find(routes, "library_out"):
        for padstack in _ses_find(library, "padstack"):
            if len(padstack) > 1:
                padstacks[str(padstack[1])] = _ses_find(padstack, "shape")

    def via_geometry(padstack_id: str) -> tuple[float, float, list[str]]:
        shapes = padstacks.get(padstack_id)
        if shapes is None:
            raise ValueError(f"via padstack {padstack_id!r} is not defined in the session")
        if not shapes:
            raise ValueError(f"via padstack {padstack_id!r} has no shapes")
        layers: list[str] = []
        diameters: set[float] = set()
        for shape in shapes:
            circle = _ses_find(shape, "circle")
            if not circle or len(circle[0]) < 3:
                raise ValueError(
                    f"via padstack {padstack_id!r} is not a circle; only round vias can be imported"
                )
            layers.append(str(circle[0][1]))
            diameters.add(round(float(circle[0][2]) / per_mm, 4))
        if len(diameters) != 1:
            sizes = ", ".join(f"{size:g}" for size in sorted(diameters))
            raise ValueError(
                f"via padstack {padstack_id!r} has different sizes on different layers "
                f"({sizes} mm); only vias of one size can be imported"
            )
        return diameters.pop(), round(_ses_via_drill_mm(padstack_id), 4), layers

    tracks: list[dict[str, Any]] = []
    vias: list[dict[str, Any]] = []
    for network in _ses_find(routes, "network_out"):
        for net in _ses_find(network, "net"):
            name = str(net[1])
            for wire in _ses_find(net, "wire"):
                for path in _ses_find(wire, "path"):
                    if len(path) < 3:
                        raise ValueError(f"net {name}: a wire path has no layer or width")
                    layer, width = str(path[1]), float(path[2]) / per_mm
                    numbers = [float(value) for value in path[3:]]
                    if len(numbers) % 2 or len(numbers) < 4:
                        raise ValueError(
                            f"net {name}: a wire path on {layer} has {len(numbers)} "
                            "coordinate value(s); it needs x y pairs, at least two"
                        )
                    points = list(zip(numbers[0::2], numbers[1::2], strict=True))
                    for (x1, y1), (x2, y2) in zip(points, points[1:], strict=False):
                        tracks.append(
                            {
                                "net": name,
                                "layer": layer,
                                "width": round(width, 4),
                                "x1": round(x1 / per_mm, 4),
                                "y1": round(-y1 / per_mm, 4),
                                "x2": round(x2 / per_mm, 4),
                                "y2": round(-y2 / per_mm, 4),
                            }
                        )
            for via in _ses_find(net, "via"):
                # (via padstack x1 y1 [x2 y2 ...] [(sub-lists)]): one via per position,
                # as KiCad's own import makes them.
                coords: list[float] = []
                for value in via[2:]:
                    if isinstance(value, list):
                        break
                    coords.append(float(value))
                if not coords or len(coords) % 2:
                    raise ValueError(
                        f"net {name}: a via has {len(coords)} coordinate value(s); it needs "
                        "x y pairs"
                    )
                diameter, drill, layers = via_geometry(str(via[1]))
                for x, y in zip(coords[0::2], coords[1::2], strict=True):
                    vias.append(
                        {
                            "net": name,
                            "x": round(x / per_mm, 4),
                            "y": round(-y / per_mm, 4),
                            "diameter": diameter,
                            "drill": drill,
                            "layers": list(layers),
                        }
                    )
    return tracks, vias
