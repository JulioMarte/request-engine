import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src" / "request_engine"
HTTP_ENTRYPOINT = SRC_ROOT / "entrypoints" / "http"
MODULES_ROOT = SRC_ROOT / "modules"

HTTP_MODULES = {"requests", "catalog", "booking", "queue"}
OPERATIONAL_HTTP_MODULES = {"tenancy", "catalog", "booking"}
# Entrypoint-local process composition, security/authentication and error
# adapters, plus discovery projections, are permitted here. Business transport
# remains module-owned.
ENTRYPOINT_ALLOWED_PYTHON = {
    "__init__.py",
    "app.py",
    "capabilities.py",
    # Invalidation-only change feed (ADR 0020): per-topic authorization with
    # existing owner read capabilities and the single fact->topic routing table.
    # It carries no owner data; clients re-read through module-owned reads.
    "change_topics.py",
    "changes_stream.py",
    "discovery_app.py",
    "discovery_availability_app.py",
    "errors.py",
    "error_handlers.py",
    # Installation ceremony HTTP boundary (ADR 0014): a dedicated SetupSession
    # authorization surface, deliberately distinct from Principal authorization.
    "instance_setup.py",
    "module_composition.py",
    "native_auth.py",
    "native_auth_errors.py",
    # Native identity recovery by emailed proof ending in a passkey (ADR 0026): the same
    # platform identity trust boundary as native_auth.py, split out for locality. It
    # carries no business transport (invitation-bound enrollment lives in tenancy/api).
    "native_passkey_recovery.py",
    # Native sign-in on a new device with a WhatsApp code (ADR 0027): same platform
    # identity trust boundary as native_auth.py; no business transport.
    "native_sign_in_code.py",
    # Optional password added from a recent passkey session (ADR 0028): same platform
    # identity trust boundary as native_auth.py; no business transport.
    "native_password_set.py",
    "native_runtime.py",
    # MCP transport projection of the authorized operation catalog (ADR 0018). It
    # owns no business transport: tools re-enter the owner operations over HTTP.
    "mcp_gateway.py",
    "mcp_tools.py",
    "operation_catalog.py",
    "operational_app.py",
    "operational_composition.py",
    "operational_errors.py",
    "operator_resolution.py",
    # Provider-event callback trust boundary: authenticates a provider
    # connection and persists before interpretation; it owns no business
    # transport (interpretation runs in the fenced ProviderEvent worker).
    "provider_callbacks.py",
    # Private platform-plane composition only; Tenancy owns its DTOs and commands.
    "platform_control_app.py",
    "security.py",
}


def _imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    imports: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.append(node.module)
    return imports


def test_http_business_transport_is_owned_by_modules() -> None:
    actual_python = {path.name for path in HTTP_ENTRYPOINT.glob("*.py")}
    assert actual_python <= ENTRYPOINT_ALLOWED_PYTHON

    for module_name in HTTP_MODULES:
        api_root = MODULES_ROOT / module_name / "api"
        assert (api_root / "__init__.py").is_file()
        assert (api_root / "router.py").is_file()
        assert (api_root / "models.py").is_file()


def test_http_entrypoint_composes_module_api_surfaces_only() -> None:
    violations: list[str] = []
    for path in HTTP_ENTRYPOINT.glob("*.py"):
        for import_name in _imports(path):
            prefix = "request_engine.modules."
            if not import_name.startswith(prefix):
                continue
            parts = import_name.split(".")
            if len(parts) < 4 or parts[3] != "api":
                violations.append(f"{path.relative_to(REPO_ROOT)} -> {import_name}")
    assert violations == []


def test_entrypoints_do_not_reach_into_module_adapters() -> None:
    violations: list[str] = []
    entrypoints_root = SRC_ROOT / "entrypoints"
    for path in entrypoints_root.rglob("*.py"):
        for import_name in _imports(path):
            if import_name.startswith("request_engine.modules.") and ".adapters." in import_name:
                violations.append(f"{path.relative_to(REPO_ROOT)} -> {import_name}")
    assert violations == []


def test_http_authentication_surface_is_explicit_platform_contract() -> None:
    surface = SRC_ROOT / "platform" / "security" / "http.py"
    assert surface.is_file()
    source = surface.read_text(encoding="utf-8")
    assert "class ActorResolver(Protocol)" in source
    assert "class AuthenticationRequired(Exception)" in source


def test_http_module_installers_are_connection_surfaces() -> None:
    for module_name in HTTP_MODULES:
        source = (MODULES_ROOT / module_name / "api" / "__init__.py").read_text(encoding="utf-8")
        assert "def install_http(" in source
        assert "session_factory: SessionFactory" in source
        assert "actor_resolver: ActorResolver" in source


def test_operational_http_module_installers_are_connection_surfaces() -> None:
    for module_name in OPERATIONAL_HTTP_MODULES:
        source = (MODULES_ROOT / module_name / "api" / "__init__.py").read_text(encoding="utf-8")
        assert "def install_operational_http(" in source
        assert "session_factory: SessionFactory" in source
        assert "actor_resolver: ActorResolver" in source


def test_single_app_composition_is_the_only_business_plus_operational_root() -> None:
    # Accepted single-app composition (owner decision): create_app mounts the
    # business modules AND the operational configuration modules on one app.
    # create_operational_app remains the operator-only subset composition and
    # must never grow business module composition of its own.
    public_source = (HTTP_ENTRYPOINT / "app.py").read_text(encoding="utf-8")
    operational_source = (HTTP_ENTRYPOINT / "operational_app.py").read_text(encoding="utf-8")
    assert "module_composition" in public_source
    assert "operational_composition" in public_source
    assert "operational_composition" in operational_source
    assert "module_composition" not in operational_source
