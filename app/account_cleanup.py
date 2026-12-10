"""Apagar do assistente uma conta Google e tudo o que veio dela (troca de conta).

Para que serve: a conta lida pelo assistente mudou (a de desenvolvimento sai, a definitiva
entra). Como cada Empresa tem uma única conta (ver app/google_auth.py), a conta nova só
pode entrar depois que a antiga sai. E o que a conta antiga coletou não deve continuar
misturado ao que a nova vai coletar.

Por que em duas etapas (levantamento e execução):
- apagar é irreversível (só volta restaurando o backup), então o comando, por padrão,
  só CONTA o que seria apagado e não muda nada;
- para apagar de fato é preciso pedir --executar e digitar de novo o e-mail da conta em
  --confirmo. Digitar o e-mail evita apagar a conta errada por um comando copiado.

Os dois escopos:
- "conta": só o que veio da conta Google (e-mails, agenda, Drive) e o que foi calculado a
  partir disso (classificações, fatos, alertas, rascunhos...). Transcrições ficam.
- "empresa": todo o conteúdo da Empresa da conta, inclusive transcrições e reuniões ao
  vivo. É o escopo para "zerar" uma Empresa de teste.

Nos dois escopos ficam os cadastros (Empresa, projetos, pessoas, tags, regras de alerta),
o histórico de gasto do Claude (é a base do teto mensal de US$ 10) e o log de auditoria.

Por que uma transação só: ou tudo é apagado, ou nada. Se der erro no meio, o banco volta
ao estado de antes, sem deixar meio conteúdo órfão.
"""

# dataclass cria classes simples de dados sem escrever o __init__ à mão.
# field permite dar uma lista vazia como valor padrão.
from dataclasses import dataclass, field

# Ferramentas de consulta e de apagar/atualizar em massa.
from sqlalchemy import delete, func, select, update

# Session: conversa com o banco.
from sqlalchemy.orm import Session

# Guarda dos arquivos originais (e-mails .eml, anexos, arquivos do Drive).
from app.ingestion.storage import FileStore

# Tabelas envolvidas.
from app.models import (
    Alert,
    Attachment,
    Briefing,
    BronzeItem,
    Company,
    CreatedEvent,
    DriveFolder,
    DriveItem,
    EmailDraft,
    Fact,
    FactExtraction,
    GmailLabelTag,
    IngestionRun,
    ItemClassification,
    LiveMeeting,
    Meeting,
    MeetingAttendee,
    OAuthToken,
    ReplyDismissal,
    SourceKind,
    Tag,
    TaggedItem,
    TranscriptSegment,
    Utterance,
    audit,
)

# Os escopos aceitos.
SCOPES = ("conta", "empresa")

# Fontes que vêm da conta Google (as que o escopo "conta" apaga).
ACCOUNT_SOURCES = (SourceKind.GMAIL, SourceKind.CALENDAR, SourceKind.DRIVE)

# Provedor gravado na tabela de tokens (o mesmo de app/google_auth.py).
PROVIDER = "google"


# Erro de uso: conta inexistente, escopo inválido, confirmação errada.
class CleanupError(RuntimeError):
    # Nada a acrescentar além do nome.
    pass


# O levantamento: o que seria apagado, e o que fica.
@dataclass
class Plan:
    # Empresa da conta.
    company_id: int
    # Nome da Empresa, para mostrar.
    company_name: str
    # A conta.
    account_email: str
    # "conta" ou "empresa".
    scope: str
    # Linhas (rótulo, quantidade) do que seria apagado, na ordem de exibição.
    counts: list[tuple[str, int]] = field(default_factory=list)
    # Linhas (rótulo, quantidade) do que fica.
    kept: list[tuple[str, int]] = field(default_factory=list)
    # O que fica e não é contado (os cadastros).
    notes: list[str] = field(default_factory=list)
    # Arquivos do disco que ficam sem uso (só eles são apagados do disco).
    files: list[str] = field(default_factory=list)
    # Soma do tamanho desses arquivos, em bytes.
    files_bytes: int = 0
    # Eventos "Na agenda" ainda ativos na agenda da conta antiga.
    active_events: int = 0

    # Texto do levantamento para o terminal.
    def describe(self) -> str:
        # Cabeçalho.
        lines = [
            f"Conta: {self.account_email}",
            f"Empresa: {self.company_name} (id {self.company_id})",
            f"Escopo: {self.scope}",
            "",
            "SERIA APAGADO:",
        ]
        # Uma linha por tabela; :>8 alinha o número à direita em 8 posições.
        lines += [f"  {n:>8}  {label}" for label, n in self.counts]
        # Arquivos do disco, em MB (1 MB = 1024 * 1024 bytes).
        mb = self.files_bytes / (1024 * 1024)
        # Linha dos arquivos.
        lines.append(f"  {len(self.files):>8}  arquivos no disco ({mb:.1f} MB) sem outro uso")
        # O que fica.
        lines += ["", "FICA (não é apagado):"]
        # Uma linha por tabela.
        lines += [f"  {n:>8}  {label}" for label, n in self.kept]
        # Os cadastros, sem número.
        lines += [f"  {'-':>8}  {note}" for note in self.notes]
        # Aviso dos eventos que continuam na agenda do Google.
        if self.active_events:
            lines += [
                "",
                f"ATENÇÃO: {self.active_events} evento(s) criado(s) pelo assistente continuam "
                "na agenda Google da conta antiga.",
                "Para tirá-los de lá, rode ANTES: "
                f"python -m app.cli apagar-eventos-criados --empresa {self.company_id}",
            ]
        # Junta tudo com quebras de linha.
        return "\n".join(lines)


# Conta quantas linhas uma consulta devolveria.
def _count(session: Session, query) -> int:
    # select count(*) from (consulta); "or 0" troca None por zero.
    return session.scalar(select(func.count()).select_from(query.subquery())) or 0


# Encontra a linha do token da conta (e com ela, a Empresa).
def _token(session: Session, email: str) -> OAuthToken:
    # Busca pelo provedor e pelo e-mail; lower() ignora maiúsculas.
    row = session.scalar(
        select(OAuthToken).where(
            OAuthToken.provider == PROVIDER,
            func.lower(OAuthToken.account_email) == email.strip().lower(),
        )
    )
    # Não existe: avisa quais existem, para ajudar a digitar certo.
    if row is None:
        # Todas as contas conectadas.
        known = session.scalars(select(OAuthToken.account_email)).all()
        # Mensagem.
        raise CleanupError(
            f"A conta {email} não está conectada. Contas conectadas: "
            + (", ".join(known) or "nenhuma")
        )
    # A linha.
    return row


# Consulta dos ids dos itens do bronze que serão apagados.
def _items(company_id: int, scope: str):
    # Itens da Empresa.
    query = select(BronzeItem.id).where(BronzeItem.company_id == company_id)
    # No escopo "conta", só os que vieram da conta Google.
    if scope == "conta":
        # in_ = "a fonte é uma destas".
        query = query.where(BronzeItem.source.in_(ACCOUNT_SOURCES))
    # Devolve a consulta (ainda não executada).
    return query


# Consulta das reuniões que serão apagadas.
def _meetings(company_id: int, scope: str):
    # Reuniões da Empresa.
    query = select(Meeting.id).where(Meeting.company_id == company_id)
    # No escopo "conta", só as que vieram de um evento da agenda (as criadas a partir de
    # uma transcrição importada sem evento ficam, junto com a transcrição).
    if scope == "conta":
        # is_not(None) = "tem um evento da agenda".
        query = query.where(Meeting.calendar_event_id.is_not(None))
    # A consulta.
    return query


# Consulta das reuniões ao vivo (extensão) que serão apagadas: só no escopo "empresa".
def _live(company_id: int, scope: str):
    # Reuniões ao vivo da Empresa.
    query = select(LiveMeeting.id).where(LiveMeeting.company_id == company_id)
    # No escopo "conta", nenhuma.
    if scope == "conta":
        # Nenhum id é negativo: a consulta não devolve nada.
        query = query.where(LiveMeeting.id < 0)
    # A consulta.
    return query


# Arquivos do disco usados pelos itens que serão apagados e por nenhum outro.
def _orphan_files(session: Session, items) -> list[str]:
    # Caminhos dos anexos dos itens.
    keys = set(
        session.scalars(
            select(Attachment.object_key).where(
                Attachment.bronze_item_id.in_(items), Attachment.object_key.is_not(None)
            )
        )
    )
    # O .eml de cada e-mail e o arquivo de cada versão do Drive ou transcrição importada.
    for name in ("eml", "arquivo"):
        # extra[name].astext lê o campo do JSON como texto.
        keys |= set(
            session.scalars(
                select(BronzeItem.extra[name].astext).where(
                    BronzeItem.id.in_(items), BronzeItem.extra[name].astext.is_not(None)
                )
            )
        )
    # Nenhum arquivo: nada a conferir.
    if not keys:
        return []
    # Os mesmos arquivos usados por anexos que FICAM (o mesmo PDF pode estar em outra Empresa).
    used = set(
        session.scalars(
            select(Attachment.object_key).where(
                Attachment.object_key.in_(keys), Attachment.bronze_item_id.not_in(items)
            )
        )
    )
    # E por itens que ficam (.eml ou arquivo).
    for name in ("eml", "arquivo"):
        # Mesma ideia, no JSON do item.
        used |= set(
            session.scalars(
                select(BronzeItem.extra[name].astext).where(
                    BronzeItem.extra[name].astext.in_(keys), BronzeItem.id.not_in(items)
                )
            )
        )
    # Só os que ninguém mais usa, em ordem (para o resultado ser sempre o mesmo).
    return sorted(keys - used)


# Monta o levantamento, sem mudar nada no banco nem no disco.
def plan(session: Session, store: FileStore, email: str, scope: str) -> Plan:
    """O que seria apagado da conta `email` no escopo `scope` ("conta" ou "empresa")."""
    # Escopo desconhecido: recusa.
    if scope not in SCOPES:
        raise CleanupError(f"Escopo inválido: {scope}. Use: {', '.join(SCOPES)}")
    # Token e Empresa.
    token = _token(session, email)
    # Id da Empresa.
    cid = token.company_id
    # A Empresa.
    company = session.get(Company, cid)
    # Subconsultas reaproveitadas.
    items = _items(cid, scope)
    # Reuniões.
    meetings = _meetings(cid, scope)
    # Reuniões ao vivo.
    live = _live(cid, scope)
    # Fatos tirados dos itens.
    facts = select(Fact.id).where(Fact.source_item_id.in_(items))
    # Itens por fonte, para mostrar separado.
    by_source = lambda kind: _count(session, items.where(BronzeItem.source == kind))  # noqa: E731
    # O levantamento.
    result = Plan(
        company_id=cid,
        company_name=company.name if company else "?",
        account_email=token.account_email,
        scope=scope,
    )
    # O que seria apagado, na ordem em que faz sentido ler.
    result.counts = [
        ("e-mails", by_source(SourceKind.GMAIL)),
        ("eventos da agenda guardados como item", by_source(SourceKind.CALENDAR)),
        ("versões de arquivos do Drive", by_source(SourceKind.DRIVE)),
        ("transcrições de reunião", by_source(SourceKind.MEET_TRANSCRIPT)),
        ("itens de Google Chat", by_source(SourceKind.GOOGLE_CHAT)),
        ("itens digitados à mão", by_source(SourceKind.MANUAL)),
        (
            "anexos (registros no banco)",
            _count(session, select(Attachment.id).where(Attachment.bronze_item_id.in_(items))),
        ),
        (
            "falas de transcrição",
            _count(session, select(Utterance.id).where(Utterance.bronze_item_id.in_(items))),
        ),
        (
            "classificações por projeto",
            _count(
                session,
                select(ItemClassification.bronze_item_id).where(
                    ItemClassification.bronze_item_id.in_(items)
                ),
            ),
        ),
        (
            "leituras de fatos pelo Claude",
            _count(
                session,
                select(FactExtraction.bronze_item_id).where(
                    FactExtraction.bronze_item_id.in_(items)
                ),
            ),
        ),
        ("fatos", _count(session, facts)),
        ("alertas", _count(session, select(Alert.id).where(Alert.fact_id.in_(facts)))),
        (
            "rascunhos de resposta",
            _count(session, select(EmailDraft.id).where(EmailDraft.bronze_item_id.in_(items))),
        ),
        (
            "dispensas da lista Para responder",
            _count(
                session,
                select(ReplyDismissal.bronze_item_id).where(
                    ReplyDismissal.bronze_item_id.in_(items)
                ),
            ),
        ),
        (
            "tags em itens",
            _count(session, select(TaggedItem.tag_id).where(TaggedItem.bronze_item_id.in_(items))),
        ),
        ("reuniões", _count(session, meetings)),
        (
            "participantes de reunião (da agenda)",
            _count(
                session, select(MeetingAttendee.id).where(MeetingAttendee.meeting_id.in_(meetings))
            ),
        ),
        ("reuniões ao vivo (extensão)", _count(session, live)),
        (
            "trechos de transcrição ao vivo",
            _count(
                session,
                select(TranscriptSegment.id).where(
                    TranscriptSegment.session_id.in_(
                        select(LiveMeeting.session_id).where(LiveMeeting.id.in_(live))
                    )
                ),
            ),
        ),
        (
            "eventos da página Na agenda (registros)",
            _count(session, select(CreatedEvent.id).where(CreatedEvent.company_id == cid)),
        ),
        (
            "briefings diários",
            _count(session, select(Briefing.id).where(Briefing.company_id == cid)),
        ),
        (
            "arquivos do Drive conhecidos",
            _count(session, select(DriveItem.id).where(DriveItem.company_id == cid)),
        ),
        (
            "pastas do Drive monitoradas",
            _count(session, select(DriveFolder.id).where(DriveFolder.company_id == cid)),
        ),
        (
            "rótulos do Gmail ligados a tags",
            _count(
                session,
                select(GmailLabelTag.label_id).where(
                    GmailLabelTag.tag_id.in_(select(Tag.id).where(Tag.company_id == cid))
                ),
            ),
        ),
        (
            "rodadas de coleta",
            _count(session, select(IngestionRun.id).where(IngestionRun.company_id == cid)),
        ),
        ("conta conectada (token do Google)", 1),
    ]
    # O que fica: itens da Empresa fora do escopo (transcrições, no escopo "conta").
    remaining = select(BronzeItem.id).where(
        BronzeItem.company_id == cid, BronzeItem.id.not_in(items)
    )
    # Lista do que fica (os cadastros não são contados: aparecem só como lembrete).
    result.kept = [("itens da Empresa fora do escopo", _count(session, remaining))]
    # Lembretes, sem número.
    result.notes = [
        "cadastros: Empresa, projetos, pessoas, tags e regras de alerta",
        "histórico de gasto do Claude (base do teto mensal)",
        "log de auditoria",
    ]
    # Arquivos que ficam sem uso.
    result.files = _orphan_files(session, items)
    # Tamanho somado (arquivo que já sumiu do disco conta zero).
    result.files_bytes = sum(store.size(key) for key in result.files)
    # Eventos ativos na agenda (criados e ainda não apagados).
    result.active_events = _count(
        session,
        select(CreatedEvent.id).where(
            CreatedEvent.company_id == cid, CreatedEvent.removed_at.is_(None)
        ),
    )
    # Pronto.
    return result


# Apaga de fato. Só roda com a confirmação certa.
def execute(
    session: Session,
    store: FileStore,
    email: str,
    scope: str,
    *,
    # O e-mail digitado de novo, como confirmação.
    confirm: str,
    # Quem pediu (vai para o log de auditoria).
    actor: str = "terminal",
) -> Plan:
    """Apaga tudo o que `plan` lista, numa transação só, e os arquivos sem uso do disco."""
    # Levantamento primeiro: é ele que vai para o log de auditoria.
    result = plan(session, store, email, scope)
    # A confirmação precisa ser o e-mail exato da conta.
    if confirm.strip().lower() != result.account_email.lower():
        raise CleanupError(
            f"Confirmação diferente da conta. Para apagar, use --confirmo {result.account_email}"
        )
    # Id da Empresa.
    cid = result.company_id
    # Subconsultas.
    items = _items(cid, scope)
    # Reuniões.
    meetings = _meetings(cid, scope)
    # Reuniões ao vivo.
    live = _live(cid, scope)
    # Fatos.
    facts = select(Fact.id).where(Fact.source_item_id.in_(items))

    # A ordem importa: primeiro o que aponta para outras linhas sem "apagar em cascata".
    # synchronize_session=False: não tenta acertar objetos já carregados (não há nenhum).
    # 1. Fatos que ficam e apontam para um fato que sai ("substituído por"): solta a ligação.
    session.execute(
        update(Fact)
        .where(Fact.superseded_by_id.in_(facts), Fact.id.not_in(facts))
        .values(superseded_by_id=None)
        .execution_options(synchronize_session=False)
    )
    # 2. Fatos (os alertas deles saem juntos, em cascata; eventos Na agenda ficam sem fato).
    session.execute(
        delete(Fact).where(Fact.id.in_(facts)).execution_options(synchronize_session=False)
    )
    # 3. Eventos da página Na agenda: registros de eventos na agenda da conta antiga.
    session.execute(delete(CreatedEvent).where(CreatedEvent.company_id == cid))
    # 4. Briefings: a foto de cada manhã mistura agenda, e-mails e fatos da conta.
    session.execute(delete(Briefing).where(Briefing.company_id == cid))
    # 5. Arquivos do Drive conhecidos (apontam para itens do bronze; tags saem em cascata).
    session.execute(delete(DriveItem).where(DriveItem.company_id == cid))
    # 6. Pastas do Drive monitoradas: são pastas do Drive da conta antiga.
    session.execute(delete(DriveFolder).where(DriveFolder.company_id == cid))
    # 7. Rótulos do Gmail ligados a tags: os ids de rótulo são da conta antiga.
    session.execute(
        delete(GmailLabelTag)
        .where(GmailLabelTag.tag_id.in_(select(Tag.id).where(Tag.company_id == cid)))
        .execution_options(synchronize_session=False)
    )
    # 8. Trechos ao vivo das reuniões ao vivo que saem (ligados pelo session_id, sem chave).
    session.execute(
        delete(TranscriptSegment)
        .where(
            TranscriptSegment.session_id.in_(
                select(LiveMeeting.session_id).where(LiveMeeting.id.in_(live))
            )
        )
        .execution_options(synchronize_session=False)
    )
    # 9. Reuniões ao vivo (participantes e falantes saem em cascata).
    session.execute(
        delete(LiveMeeting)
        .where(LiveMeeting.id.in_(live))
        .execution_options(synchronize_session=False)
    )
    # 10. Reuniões (participantes saem em cascata; transcrições que ficam perdem a ligação).
    session.execute(
        delete(Meeting).where(Meeting.id.in_(meetings)).execution_options(synchronize_session=False)
    )
    # 11. Itens do bronze. Em cascata saem: anexos, falas, classificações, leituras de
    # fatos, rascunhos, dispensas e tags dos itens.
    session.execute(
        delete(BronzeItem)
        .where(BronzeItem.id.in_(items))
        .execution_options(synchronize_session=False)
    )
    # 12. Rodadas de coleta: sem elas, a conta nova começa a coleta "a partir de agora".
    session.execute(delete(IngestionRun).where(IngestionRun.company_id == cid))
    # 13. O token: a Empresa fica livre para receber a conta nova.
    session.execute(
        delete(OAuthToken).where(
            OAuthToken.provider == PROVIDER, OAuthToken.account_email == result.account_email
        )
    )
    # Registra no log de auditoria, com as contagens (o que foi apagado fica provado).
    audit(
        session,
        actor,
        "conta_google_apagada",
        target=result.account_email,
        company_id=cid,
        escopo=scope,
        apagado={label: n for label, n in result.counts},
        arquivos=len(result.files),
    )
    # Grava tudo de uma vez. Se algo acima falhou, nada foi gravado.
    session.commit()
    # Só depois do banco: apaga do disco os arquivos que ninguém mais usa. Se falhar aqui,
    # sobram arquivos sem uso, o que não quebra nada (e é o lado seguro do erro).
    for key in result.files:
        # Apaga (se já não existir, ignora).
        store.delete(key)
    # O levantamento do que foi apagado.
    return result
