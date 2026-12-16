from sqlalchemy import func
from app.models import db, User, Role, ProcessoSEI

ELIGIBLE_ROLES = {"analyst"}


def get_usuarios_elegiveis() -> list[User]:
    """Retorna apenas os analistas ativos (administradores ficam fora da fila)."""
    return (
        User.query.join(User.roles)
        .filter(
            User.is_active.is_(True),
            Role.name.in_(ELIGIBLE_ROLES),
            ~User.roles.any(Role.name == "admin"),
        )
        .distinct()
        .order_by(User.id.asc())
        .all()
    )

def selecionar_usuario_menor_carga(usuarios_elegiveis: list[User] | None = None) -> str | None:
    """
    Seleciona o username do usuário ativo com menor carga atual de tasks pendentes.
    Em caso de empate, desempata pelo menor total de tasks atribuídas e pelo ID.
    """
    if usuarios_elegiveis is None:
        usuarios_elegiveis = get_usuarios_elegiveis()

    if not usuarios_elegiveis:
        return None

    usernames = [u.username for u in usuarios_elegiveis]

    pendentes_rows = (
        db.session.query(ProcessoSEI.analista, func.count(ProcessoSEI.id))
        .filter(
            ProcessoSEI.analista.in_(usernames),
            ProcessoSEI.status != "Concluído",
        )
        .group_by(ProcessoSEI.analista)
        .all()
    )
    pendentes_map = {analista: count for analista, count in pendentes_rows}

    totais_rows = (
        db.session.query(ProcessoSEI.analista, func.count(ProcessoSEI.id))
        .filter(ProcessoSEI.analista.in_(usernames))
        .group_by(ProcessoSEI.analista)
        .all()
    )
    totais_map = {analista: count for analista, count in totais_rows}

    escolhido = min(
        usuarios_elegiveis,
        key=lambda u: (
            pendentes_map.get(u.username, 0),
            totais_map.get(u.username, 0),
            u.id,
        ),
    )
    return escolhido.username


def distribuir_processos_sem_responsavel() -> int:
    """
    Distribui processos que ainda não possuem analista definido,
    mantendo o equilíbrio numSeis / numFuncionarios pela menor carga.
    """
    usuarios = get_usuarios_elegiveis()
    if not usuarios:
        return 0

    sem_dono = (
        ProcessoSEI.query.filter(
            db.or_(ProcessoSEI.analista.is_(None), ProcessoSEI.analista == "")
        )
        .order_by(ProcessoSEI.id.asc())
        .all()
    )

    atribuidos = 0
    for processo in sem_dono:
        responsavel = selecionar_usuario_menor_carga(usuarios)
        if responsavel:
            processo.analista = responsavel
            db.session.flush()
            atribuidos += 1

    if atribuidos > 0:
        db.session.commit()

    return atribuidos

def resolver_responsavel_por_sei(sei_username: str | None) -> str | None:
    """
    Busca um analista ativo pelo sei_username (ex.: 'nome.sobrenome').
    Se não encontrar ou vier vazio, distribui automaticamente pela menor carga.
    """
    if sei_username:
        alvo = sei_username.strip().lower()
        usuario = (
            User.query.join(User.roles)
            .filter(
                User.is_active.is_(True),
                func.lower(User.sei_username) == alvo,
                Role.name == "analyst",
                ~User.roles.any(Role.name == "admin"),
            )
            .first()
        )
        if usuario:
            return usuario.username

    return selecionar_usuario_menor_carga()
