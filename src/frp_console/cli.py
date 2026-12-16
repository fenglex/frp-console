"""Command-line interface: server bootstrap, config ops, pushes, rollback, doctor."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import typer

from . import __version__
from .app import service

from .app.service import ServiceError
from .settings import Settings, load_settings

app = typer.Typer(add_completion=False, no_args_is_help=True, help="frp-console 控制台 CLI")
frps_app = typer.Typer(help="管理 frps 实例")
client_app = typer.Typer(help="管理客户端与隧道")
user_app = typer.Typer(help="管理控制台用户")
app.add_typer(frps_app, name="frps")
app.add_typer(client_app, name="client")
app.add_typer(user_app, name="user")


def _init_db() -> None:
    from .app.db import init_db, init_engine

    settings = load_settings()
    init_engine(settings.db_path)
    init_db()


@app.callback()
def _root_callback() -> None:
    """Every CLI command needs the DB engine ready."""
    _init_db()


def _settings() -> Settings:
    settings = load_settings()
    return settings


def _err(e: ServiceError) -> int:
    detail = f"（{e.detail}）" if e.detail else ""
    typer.secho(f"错误：{e.message}{detail}", fg=typer.colors.RED, err=True)
    return 2 if e.code in (400, 422) else (3 if e.code == 404 else 4)


def _echo_client(c) -> None:
    typer.echo(f"{c.id:<4} {c.name:<20} grp={c.grp:<12} frps={c.frps_id} state={c.state:<8} "
               f"hash={(c.applied_hash or '-')[:8]}/{(c.desired_hash or '-')[:8]} "
               f"tunnels={len(c.tunnels)} last_seen={c.last_seen or 'never'}")


def version() -> None:
    """显示版本。"""
    typer.echo(f"frp-console {__version__}")


app.command()(version)


# ---------------------------------------------------------------------- init / serve
@app.command()
def init(
    yes: bool = typer.Option(False, "--yes", "-y", help="非交互确认（脚本用）"),
    data_dir: Path = typer.Option(None, "--data-dir", help="数据目录（默认取 FRPCONSOLE_DATA_DIR）"),
) -> None:
    """初始化服务端：建库、导入内置 frp 发行包、创建管理员。"""
    settings = load_settings()
    if data_dir:
        settings.data_dir = str(data_dir)
        settings.db_path = str(Path(settings.data_dir) / "frp_console.db")
        settings.snapshot_dir = str(Path(settings.data_dir) / "snapshots")
        settings.publish_dir = str(Path(settings.data_dir) / "publish")
    if not yes and settings.db_path.exists():
        typer.confirm(f"数据库已存在（{settings.db_path}），继续初始化（只补缺，不覆盖）？", abort=True)
    result = service.bootstrap(settings)
    typer.secho("数据库已就绪。", fg=typer.colors.GREEN)
    if result:
        typer.secho(f"管理员账号：{result[0]}", fg=typer.colors.YELLOW, bold=True)
        typer.secho(f"初始密码　：{result[1]}（只显示一次，登录后必须修改）", fg=typer.colors.YELLOW, bold=True)
    frps_rows = service.frps_list()
    if frps_rows:
        typer.echo(f"已导入 frp 发行包：{', '.join(sorted({r.frp_version for r in frps_rows}))}")


@app.command()
def serve(
    host: str = typer.Option(None, help="监听地址（默认取配置）"),
    port: int = typer.Option(None, help="监听端口（默认取配置）"),
    workers: int = typer.Option(1, help="进程数（保持 1，除非你清楚多进程的锁语义）"),
) -> None:
    """启动控制台 Web 服务（含 agent API）。"""
    import os

    host = host or os.environ.get("FRP_CONSOLE_LISTEN_HOST", "0.0.0.0")
    port = port or int(os.environ.get("FRP_CONSOLE_LISTEN_PORT", "18000"))
    import uvicorn

    from .main import create_app

    typer.echo(f"frp-console {__version__} listening on http://{host}:{port}")
    uvicorn.run(create_app(), host=host, port=port, workers=workers, log_level="info")


# ---------------------------------------------------------------------- frps
@frps_app.command("list")
def frps_list_cmd() -> None:
    """列出 frps 实例。"""
    rows = service.frps_list()
    if not rows:
        typer.echo("（无）")
        return
    for f in rows:
        typer.echo(f"{f.id:<4} {f.name:<16} {f.addr}:{f.port}  token…{f.token_hint or '-'}  clients={len(f.clients)}  {f.notes or ''}")


@frps_app.command("add")
def frps_add(
    name: str = typer.Option(..., help="名称"),
    addr: str = typer.Option(..., help="地址"),
    port: int = typer.Option(7000, help="bindPort"),
    token: str = typer.Option("", help="token（留空随机生成）"),
    notes: str = typer.Option(""),
) -> None:
    """添加 frps 实例。"""
    try:
        f = service.frps_create(_actor(), name=name, addr=addr, port=port, token=token, notes=notes)
    except ServiceError as e:
        raise typer.Exit(_err(e))
    typer.secho(f"已添加 frps {f.name}（id={f.id}）", fg=typer.colors.GREEN)


def _actor() -> str:
    return _ACTOR[0] if _ACTOR else "cli"


_ACTOR: list[str] = []


def _set_actor(name: str) -> None:
    _ACTOR.clear()
    _ACTOR.append(name)


@frps_app.command("update")
def frps_update_cmd(
    target: str = typer.Argument(..., help="id 或名称"),
    name: str = typer.Option(None), addr: str = typer.Option(None), port: int = typer.Option(None),
    token: str = typer.Option(None), notes: str = typer.Option(None),
) -> None:
    try:
        service.frps_update(_actor(), target, name=name, addr=addr, port=port, token=token, notes=notes)
    except ServiceError as e:
        raise typer.Exit(_err(e))
    typer.secho("已更新", fg=typer.colors.GREEN)


@frps_app.command("delete")
def frps_delete_cmd(target: str = typer.Argument(...), force: bool = typer.Option(False, "--force", "-f")) -> None:
    try:
        service.frps_delete(_actor(), target)
    except ServiceError as e:
        raise typer.Exit(_err(e))
    typer.secho("已删除", fg=typer.colors.GREEN)


# ---------------------------------------------------------------------- client
@client_app.command("list")
def client_list_cmd() -> None:
    settings = _settings()
    for v in service.all_client_views(settings):
        _echo_client(v.client)


@client_app.command("add")
def client_add(
    name: str = typer.Option(...),
    frps: str = typer.Option(..., "--frps", help="frps id 或名称"),
    frp_version: str = typer.Option(..., help="如 0.72.1（需先 frp fetch 该版本）"),
    os_arch: str = typer.Option("linux_amd64"),
    grp: str = typer.Option("default"),
    admin_port: int = typer.Option(7400),
    notes: str = typer.Option(""),
) -> None:
    """新建客户端；打印一次性 token 与安装命令。"""
    try:
        client, token = service.client_create(_actor(), name=name, frps_id=service.frps_get(frps).id,
                                              grp=grp, frp_version=frp_version, os_arch=os_arch,
                                              admin_port=admin_port, notes=notes)
    except ServiceError as e:
        raise typer.Exit(_err(e))
    settings = _settings()
    if not settings.external_url:
        typer.secho("提示：未设置 FRP_CONSOLE_URL，安装命令里用占位符 <console-url>。", fg=typer.colors.YELLOW)
        base = "<console-url>"
    else:
        base = settings.external_url.rstrip("/")
    typer.secho(f"客户端 {client.name} 已创建（id={client.id}）", fg=typer.colors.GREEN)
    typer.secho("token（只显示一次）：", fg=typer.colors.YELLOW)
    typer.echo(token)
    typer.secho("在目标机器执行：", fg=typer.colors.YELLOW)
    typer.echo(f"curl -fsSL {base}/install.sh | bash -s -- --console {base} --token {token}")


@client_app.command("token")
def client_token_cmd(target: str = typer.Argument(...)) -> None:
    """轮换客户端 token（旧的立即失效）。"""
    try:
        token = service.client_rotate_token(_actor(), target)
    except ServiceError as e:
        raise typer.Exit(_err(e))
    typer.secho("新 token（只显示一次）：", fg=typer.colors.YELLOW)
    typer.echo(token)


@client_app.command("delete")
def client_delete_cmd(target: str = typer.Argument(...)) -> None:
    try:
        service.client_delete(_actor(), target)
    except ServiceError as e:
        raise typer.Exit(_err(e))
    typer.secho("已删除", fg=typer.colors.GREEN)


@client_app.command("show")
def client_show_cmd(target: str = typer.Argument(...)) -> None:
    settings = _settings()
    try:
        v = service.client_view(settings, target)
    except ServiceError as e:
        raise typer.Exit(_err(e))
    _echo_client(v.client)
    typer.echo(f"  frp={v.client.frp_version}/{v.client.os_arch} admin_port={v.client.admin_port} agent={v.client.agent_version or '-'}")
    for t in v.tunnels:
        r = t.remote_port if t.remote_port else (t.custom_domains or t.subdomain or "-")
        typer.echo(f"  tunnel {t.name:<20} {t.type:<6} {'visitor' if t.kind == 'visitor' else 'proxy':<7} "
                   f"{t.local_ip}:{t.local_port or '-'} -> {r} {'on' if t.enabled else 'off'}")


# ---------------------------------------------------------------------- tunnel
tunnel_app = typer.Typer(help="管理隧道")
app.add_typer(tunnel_app, name="tunnel")


@tunnel_app.command("add")
def tunnel_add(
    client: str = typer.Option(..., "--client", help="客户端 id 或名称"),
    name: str = typer.Option(...),
    type: str = typer.Option("tcp", "--type"),
    local_ip: str = typer.Option("127.0.0.1"),
    local_port: int = typer.Option(None),
    remote_port: int = typer.Option(None),
    subdomain: str = typer.Option(""),
    custom_domains: str = typer.Option("", help="逗号分隔"),
    secret_key: str = typer.Option(""),
    kind: str = typer.Option("proxy", help="proxy / visitor"),
    server_name: str = typer.Option("", help="visitor 目标代理名"),
    bind_addr: str = typer.Option("127.0.0.1"),
    bind_port: int = typer.Option(None, help="visitor 本地绑定端口"),
    extra: str = typer.Option("{}", help="高级参数 JSON"),
    notes: str = typer.Option(""),
) -> None:
    fields = dict(name=name, type=type, local_ip=local_ip, local_port=local_port, remote_port=remote_port,
                  subdomain=subdomain, custom_domains=custom_domains, secret_key=secret_key,
                  kind=kind, server_name=server_name, bind_addr=bind_addr, bind_port=bind_port,
                  extra_json=extra, notes=notes)
    try:
        cid = service.client_get(client).id
        t = service.tunnel_create(_actor(), cid, **fields)
    except ServiceError as e:
        raise typer.Exit(_err(e))
    typer.secho(f"隧道 {t.name} 已创建（客户端期望配置已更新，记得 push）", fg=typer.colors.GREEN)


@tunnel_app.command("update")
def tunnel_update_cmd(tunnel_id: int, extra: str = typer.Option(None), notes: str = typer.Option(None)) -> None:
    fields = {}
    if extra is not None:
        fields["extra_json"] = extra
    if notes is not None:
        fields["notes"] = notes
    try:
        service.tunnel_update(_actor(), tunnel_id, **fields)
    except ServiceError as e:
        raise typer.Exit(_err(e))
    typer.secho("已更新", fg=typer.colors.GREEN)


@tunnel_app.command("delete")
def tunnel_delete_cmd(tunnel_id: int) -> None:
    try:
        service.tunnel_delete(_actor(), tunnel_id)
    except ServiceError as e:
        raise typer.Exit(_err(e))
    typer.secho("已删除（记得 push）", fg=typer.colors.GREEN)


def _toggle(tunnel_id: int, enabled: bool) -> None:
    try:
        service.tunnel_set_enabled(_actor(), tunnel_id, enabled)
    except ServiceError as e:
        raise typer.Exit(_err(e))
    typer.secho("已更新（记得 push）", fg=typer.colors.GREEN)


@tunnel_app.command("enable")
def tunnel_enable_cmd(tunnel_id: int) -> None:
    _toggle(tunnel_id, True)


@tunnel_app.command("disable")
def tunnel_disable_cmd(tunnel_id: int) -> None:
    _toggle(tunnel_id, False)


# ---------------------------------------------------------------------- config ops
frp_app = typer.Typer(help="管理 frp 发行包缓存")
app.add_typer(frp_app, name="frp")


@frp_app.command("fetch")
def frp_fetch_cmd(version: str = typer.Argument(...), arch: str = typer.Option(None, help="默认服务器平台")) -> None:
    """从 GitHub 下载 frp 发行包到控制台缓存（供客户端安装时下发）。"""
    settings = _settings()
    try:
        path = service.frp_fetch(version, settings, arch=arch)
    except ServiceError as e:
        raise typer.Exit(_err(e))
    typer.secho(f"frp {version} 就绪：{path}", fg=typer.colors.GREEN)


@frp_app.command("import")
def frp_import_cmd(file: Path = typer.Argument(..., help="frp_<ver>_<os>_<arch>.tar.gz 文件")) -> None:
    """离线导入 frp 发行包（服务器无法直连 GitHub 时用）。"""
    settings = _settings()
    try:
        path = service.frp_import(file, settings)
    except ServiceError as e:
        raise typer.Exit(_err(e))
    typer.secho(f"已导入：{path}", fg=typer.colors.GREEN)


@frp_app.command("list")
def frp_list_cmd() -> None:
    """列出缓存中的 frp 发行包。"""
    rows = service.frp_list(_settings())
    if not rows:
        typer.echo("（无，先 frp fetch <版本> 或 frp import <文件>）")
        return
    for r in rows:
        flag = "" if r["frpc"] else "  [缺 frpc 二进制]"
        typer.echo(f"{r['version']:<10} {r['os']}_{r['arch']:<8} sha256={r['sha256'][:12]} source={r['source'] or '-'}{flag}")


@app.command()
def render(target: str = typer.Argument(...), out: Path = typer.Option(None, "--out", help="写到文件而不只是打印")) -> None:
    """渲染某客户端的期望 frpc.toml（只读，不落库）。"""
    settings = _settings()
    try:
        result = service.render_only(settings, target)
    except ServiceError as e:
        raise typer.Exit(_err(e))
    if out:
        out.write_text(result.config_text, encoding="utf-8")
        typer.secho(f"已写入 {out}（sha256={result.config_hash}）", fg=typer.colors.GREEN)
    else:
        typer.echo(result.config_text)


@app.command()
def verify(target: str = typer.Argument(...)) -> None:
    """对当前期望配置执行 frpc verify。"""
    settings = _settings()
    try:
        result = service.verify_desired(settings, _actor(), target)
    except ServiceError as e:
        raise typer.Exit(_err(e))
    if result.ok:
        typer.secho("verify 通过", fg=typer.colors.GREEN)
    else:
        typer.secho("verify 失败：", fg=typer.colors.RED)
        typer.echo(result.output or "(no output)")
        raise typer.Exit(1)


@app.command()
def push(target: str = typer.Argument(...), note: str = typer.Option("")) -> None:
    """渲染→校验→存快照→发布配置（客户端随后拉取并 reload）。"""
    settings = _settings()
    try:
        out = service.push_publish(settings, _actor(), service.client_get(target).id, note)
    except ServiceError as e:
        raise typer.Exit(_err(e))
    typer.secho(f"已发布 push#{out.push.id} 快照#{out.snapshot.id if out.snapshot else '-'} hash={out.push.sha256[:12]} "
                f"重启需求={'是' if out.push.restart_required else '否'}", fg=typer.colors.GREEN)
    typer.echo("客户端将在下一次 agent 轮询（≤60s）时拉取并生效。")


@app.command()
def rollback(target: str = typer.Argument(...), snapshot_id: int = typer.Option(..., "--snapshot", help="快照 id"), note: str = typer.Option("")) -> None:
    """回滚到指定快照并立即重新发布。"""
    settings = _settings()
    try:
        out = service.rollback(settings, _actor(), service.client_get(target).id, snapshot_id, note)
    except ServiceError as e:
        raise typer.Exit(_err(e))
    typer.secho(f"已回滚并发布 push#{out.push.id} 快照#{out.snapshot.id if out.snapshot else '-'} hash={out.push.sha256[:12]}", fg=typer.colors.GREEN)


@app.command()
def history(target: str = typer.Argument(None), limit: int = typer.Option(20)) -> None:
    """查看下发历史。"""
    cid = None
    if target:
        cid = service.client_get(target).id
    for p in service.push_list(cid, limit):
        typer.echo(f"#{p.id:<5} client={p.client_id:<4} {p.status:<8} snap={p.snapshot_id or '-':<6} by={p.requested_by:<10} {p.at} {p.error or ''}")


@app.command()
def status(target: str = typer.Argument(None)) -> None:
    """查看客户端状态总览（可指定单个）。"""
    settings = _settings()
    views = [service.client_view(settings, target)] if target else service.all_client_views(settings)
    for v in views:
        label = v.state_label()
        mark = {"ok": "✓", "drift": "!", "failed": "✗", "pending": "…", "offline": "?"}.get(label, " ")
        detail = v.client.state_detail or (v.render_error and f"render: {v.render_error}") or ""
        proxies = ", ".join(f"{p['name']}({p['status']})" for p in v.proxies)
        typer.echo(f"{mark} {v.client.name:<20} {label:<8} {detail}{(' | ' + proxies) if proxies else ''}")


@app.command()
def doctor(target: str = typer.Argument(None)) -> None:
    """体检：系统依赖 / frp 包 / frps 可达 / 客户端状态偏差。"""
    problems: list[tuple[str, str, str]] = service.doctor(_settings())
    bad = 0
    for level, check, msg in problems:
        mark = {"ok": "✓", "warn": "!", "error": "✗"}.get(level, " ")
        typer.echo(f"{mark} [{level:<5}] {check:<14} {msg}")
        if level == "error":
            bad += 1
    if bad:
        raise typer.Exit(1)
    typer.secho("doctor：无 error 级问题。", fg=typer.colors.GREEN)


# ---------------------------------------------------------------------- user
@user_app.command("create")
def user_create_cmd(
    username: str = typer.Argument(...),
    role: str = typer.Option("viewer", help="admin/operator/viewer"),
    password: str = typer.Option("", help="留空自动生成"),
) -> None:
    from .app.auth import gen_password

    pwd = password or gen_password(16)
    try:
        service.user_create(_actor(), username, pwd, role, must_change=True)
    except ServiceError as e:
        raise typer.Exit(_err(e))
    typer.secho(f"用户 {username}（{role}）已创建。初始密码（只显示一次）：{pwd}", fg=typer.colors.YELLOW)


@user_app.command("reset-password")
def user_reset_cmd(username: str = typer.Argument(...), password: str = typer.Option("")) -> None:
    rows = service.user_list()
    found = next((u for u in rows if u.username == username), None)
    if not found:
        typer.secho(f"用户不存在：{username}", fg=typer.colors.RED, err=True)
        raise typer.Exit(3)
    pwd = service.user_set_password(_actor(), found.id, password, must_change=True)
    typer.secho(f"新密码（只显示一次）：{pwd}", fg=typer.colors.YELLOW)


@user_app.command("list")
def user_list_cmd() -> None:
    for u in service.user_list():
        flag = " [停用]" if u.disabled else ""
        typer.echo(f"{u.id:<4} {u.username:<16} {u.role:<9} must_change={'Y' if u.must_change_pwd else '-'}{flag}")


@app.command("import")
def import_json(
    target: str = typer.Argument(..., help="客户端 id 或名称"),
    file: Path = typer.Option(None, "--file", help="JSON 文件（默认读 stdin）"),
) -> None:
    """从 JSON 导入隧道集合（数组，字段同 tunnel add；整组替换，旧隧道全删）。"""
    try:
        raw = (file.read_text(encoding="utf-8") if file else sys.stdin.read())
        items = json.loads(raw)
        if not isinstance(items, list):
            raise ValueError("需要 JSON 数组")
    except (ValueError, OSError) as e:
        typer.secho(f"JSON 解析失败：{e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(2)
    cid = service.client_get(target).id
    for it in items:
        if not isinstance(it, dict) or not it.get("name") or not it.get("type"):
            typer.secho("每项至少需要 name 与 type", fg=typer.colors.RED, err=True)
            raise typer.Exit(2)
    try:
        n = service.import_tunnels(_actor(), cid, items)
    except ServiceError as e:
        raise typer.Exit(_err(e))
    typer.secho(f"已导入 {n} 条隧道并发布（push 见变更历史）。", fg=typer.colors.GREEN)


def main() -> None:
    try:
        app()
    except ServiceError as e:  # safety net
        raise typer.Exit(_err(e))


if __name__ == "__main__":
    main()
