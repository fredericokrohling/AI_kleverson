"""Testes da troca de conta: levantar e apagar tudo o que veio de uma conta Google.

O que se prova aqui:
- o levantamento conta o que seria apagado e não muda nada;
- o escopo "conta" apaga e-mail, agenda, Drive e tudo o que foi calculado deles, e deixa
  as transcrições;
- o escopo "empresa" apaga também as transcrições e as reuniões ao vivo;
- cadastros (projetos, pessoas, tags, regras) e outras Empresas não são tocados;
- um arquivo do disco usado por outra Empresa fica; o que ficou sem uso sai;
- sem a confirmação certa, nada é apagado;
- depois de apagar, a Empresa fica sem conta, pronta para a conta nova.
"""

# Datas de exemplo.
from datetime import UTC, date, datetime

# Biblioteca de testes.
import pytest

# Consultas.
from sqlalchemy import func, select

# O que está sendo testado.
from app.account_cleanup import CleanupError, execute, plan

# Comando de terminal.
from app.cli import main as cli_main

# Criar uma segunda Empresa.
from app.companies import create_company

# Configuração (pasta dos arquivos).
from app.config import get_settings

# Guarda dos arquivos originais.
from app.ingestion.storage import FileStore

# Tabelas.
from app.models import (
    Alert,
    AlertRule,
    Attachment,
    AuditLog,
    Briefing,
    BronzeItem,
    ClassificationMethod,
    CreatedEvent,
    DriveFolder,
    DriveItem,
    EmailDraft,
    Fact,
    FactKind,
    GmailLabelTag,
    IngestionRun,
    ItemClassification,
    LiveMeeting,
    Meeting,
    MeetingAttendee,
    OAuthToken,
    Project,
    SourceKind,
    Stakeholder,
    Tag,
    TaggedItem,
    TranscriptSegment,
)

# Cadastros.
from app.projects import create_project, save_person

# Tags.
from app.tags import create_tag

# Empresa que todo teste tem.
from tests.fakes import EMPRESA

# A conta antiga (de desenvolvimento) e a de outra Empresa.
OLD = "antiga@gmail.com"
# Conta de outra Empresa, que não pode ser tocada.
OTHER = "cliente@outra.com"
# Um momento fixo.
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


# Guarda de arquivos numa pasta temporária do teste (tmp_path é dada pelo pytest).
@pytest.fixture
def store(tmp_path):
    # Pasta só deste teste.
    return FileStore(tmp_path)


# Uma conta conectada numa Empresa.
def _token(session, company_id: int, email: str) -> None:
    # Linha do token (o conteúdo criptografado não importa aqui).
    session.add(
        OAuthToken(
            company_id=company_id,
            provider="google",
            account_email=email,
            scopes=[],
            refresh_token_enc=b"x",
        )
    )


# Um item do bronze.
def _item(session, company_id: int, source: SourceKind, external_id: str, **extra):
    # Item.
    item = BronzeItem(
        company_id=company_id,
        source=source,
        external_id=external_id,
        occurred_at=NOW,
        subject=external_id,
        body_text="texto",
        content_sha256=external_id.ljust(64, "0")[:64],
        **extra,
    )
    # Prepara.
    session.add(item)
    # Gera o id.
    session.flush()
    # Devolve.
    return item


# Monta uma Empresa de teste completa ligada à conta antiga, e uma segunda Empresa que
# usa o mesmo PDF (mesmo arquivo no disco). Devolve os arquivos e a outra Empresa.
def _world(session, store: FileStore) -> dict:
    # Cadastros que devem ficar.
    project = create_project(session, EMPRESA, "Projeto Atlas", "ATL")
    # Pessoa.
    save_person(session, None, name="Márcia", email="marcia@cli.com", company_id=EMPRESA)
    # Tag.
    tag = create_tag(session, EMPRESA, "urgente")
    # Regra de alerta (geral).
    rule = AlertRule(name="Regra")
    # Prepara.
    session.add(rule)
    # Conta antiga na Empresa de teste.
    _token(session, EMPRESA, OLD)

    # Arquivos no disco: o .eml (só desta conta) e um PDF (também usado pela outra Empresa).
    eml = store.save(b"e-mail bruto", ".eml")
    # PDF compartilhado.
    pdf = store.save(b"%PDF compartilhado", ".pdf")
    # Arquivo de uma versão do Drive.
    drive_file = store.save(b"planilha", ".xlsx")
    # Arquivo de uma transcrição importada.
    vtt = store.save(b"WEBVTT", ".vtt")

    # Reunião vinda da agenda, com um participante.
    meeting = Meeting(company_id=EMPRESA, calendar_event_id="ev1", title="Status", starts_at=NOW)
    # Prepara.
    session.add(meeting)
    # Gera o id.
    session.flush()
    # Participante.
    session.add(MeetingAttendee(meeting_id=meeting.id, name="Márcia", name_key="marcia"))

    # E-mail com anexo, classificação, tag, fato, alerta, rascunho.
    mail = _item(session, EMPRESA, SourceKind.GMAIL, "m1", extra={"eml": eml})
    # Anexo.
    session.add(Attachment(bronze_item_id=mail.id, filename="a.pdf", object_key=pdf))
    # Classificação.
    session.add(
        ItemClassification(
            bronze_item_id=mail.id, project_id=project.id, method=ClassificationMethod.KEYWORD
        )
    )
    # Tag no item.
    session.add(TaggedItem(bronze_item_id=mail.id, tag_id=tag.id, rule="manual"))
    # Fato.
    fact = Fact(
        project_id=project.id,
        kind=FactKind.TASK,
        title="Enviar cronograma",
        source_item_id=mail.id,
        source_quote="texto",
    )
    # Prepara.
    session.add(fact)
    # Gera ids.
    session.flush()
    # Alerta do fato.
    session.add(Alert(company_id=EMPRESA, rule_id=rule.id, fact_id=fact.id, severity="alta"))
    # Rascunho.
    session.add(
        EmailDraft(company_id=EMPRESA, bronze_item_id=mail.id, status="ok", created_by="dona")
    )
    # Evento "Na agenda" do fato.
    session.add(
        CreatedEvent(
            company_id=EMPRESA,
            fact_id=fact.id,
            title="Prazo",
            day=date(2026, 12, 5),
            created_by="x",
        )
    )
    # Briefing.
    session.add(Briefing(company_id=EMPRESA, day=date(2026, 12, 1), generated_at=NOW, since=NOW))
    # Rótulo do Gmail ligado à tag.
    session.add(GmailLabelTag(label_id="Label_1", tag_id=tag.id, label_name="Cliente"))
    # Rodada de coleta.
    session.add(
        IngestionRun(
            source=SourceKind.GMAIL,
            account_email=OLD,
            company_id=EMPRESA,
            window_start=NOW,
            window_end=NOW,
        )
    )

    # Drive: pasta, arquivo e a versão no bronze.
    folder = DriveFolder(company_id=EMPRESA, drive_id="pasta1", name="Projeto")
    # Prepara.
    session.add(folder)
    # Gera o id.
    session.flush()
    # Versão no bronze.
    version = _item(session, EMPRESA, SourceKind.DRIVE, "d1", extra={"arquivo": drive_file})
    # Arquivo conhecido.
    session.add(
        DriveItem(
            company_id=EMPRESA,
            drive_id="arq1",
            name="plano.xlsx",
            folder_id=folder.id,
            bronze_item_id=version.id,
        )
    )

    # Transcrição importada, ligada à reunião da agenda, e a reunião ao vivo dela.
    transcript = _item(
        session,
        EMPRESA,
        SourceKind.MEET_TRANSCRIPT,
        "t1",
        meeting_id=meeting.id,
        extra={"arquivo": vtt},
    )
    # Reunião ao vivo.
    session.add(
        LiveMeeting(
            session_id="s1", company_id=EMPRESA, meeting_id=meeting.id, bronze_item_id=transcript.id
        )
    )
    # Trecho ao vivo.
    session.add(TranscriptSegment(session_id="s1", channel="voce", provider="x", text="oi"))

    # Outra Empresa, com outra conta e o mesmo PDF num e-mail.
    other = create_company(session, "Cliente B")
    # Conta.
    _token(session, other.id, OTHER)
    # E-mail.
    other_mail = _item(session, other.id, SourceKind.GMAIL, "m1")
    # Mesmo PDF.
    session.add(Attachment(bronze_item_id=other_mail.id, filename="a.pdf", object_key=pdf))
    # Grava.
    session.commit()
    # O que os testes conferem.
    return {"eml": eml, "pdf": pdf, "drive": drive_file, "vtt": vtt, "other": other.id}


# Quantas linhas uma tabela tem (opcionalmente só de uma Empresa).
def _n(session, model, company_id: int | None = None) -> int:
    # Consulta.
    query = select(func.count()).select_from(model)
    # Filtro de Empresa.
    if company_id is not None:
        # Só a Empresa pedida.
        query = query.where(model.company_id == company_id)
    # Número.
    return session.scalar(query)


# O levantamento conta e não apaga nada.
def test_plan_counts_without_changing(sessions, store):
    # Uma sessão.
    with sessions() as session:
        # Monta.
        files = _world(session, store)
        # Levantamento do escopo "conta".
        result = plan(session, store, OLD, "conta")
        # Contagens por rótulo.
        counts = dict(result.counts)
        # E-mail, versão do Drive, sem transcrição.
        assert counts["e-mails"] == 1 and counts["versões de arquivos do Drive"] == 1
        # A transcrição fica no escopo "conta".
        assert counts["transcrições de reunião"] == 0
        # Derivados.
        assert counts["fatos"] == 1 and counts["alertas"] == 1
        # Reunião da agenda.
        assert counts["reuniões"] == 1
        # Arquivos sem outro uso: .eml e planilha; o PDF é da outra Empresa também.
        assert sorted(result.files) == sorted([files["eml"], files["drive"]])
        # O evento ativo gera o aviso.
        assert result.active_events == 1 and "apagar-eventos-criados" in result.describe()
        # Nada mudou.
        assert _n(session, BronzeItem) == 4 and _n(session, OAuthToken) == 2
        # Escopo "empresa": a transcrição e a reunião ao vivo entram.
        counts = dict(plan(session, store, OLD, "empresa").counts)
        # Transcrição e reunião ao vivo.
        assert counts["transcrições de reunião"] == 1
        # Reunião ao vivo.
        assert counts["reuniões ao vivo (extensão)"] == 1


# Escopo "conta": sai o que veio da conta; ficam transcrições, cadastros e a outra Empresa.
def test_execute_account_scope(sessions, store):
    # Uma sessão.
    with sessions() as session:
        # Monta.
        files = _world(session, store)
        # Apaga.
        execute(session, store, OLD, "conta", confirm=OLD.upper())
    # Sessão nova, para ler o banco depois do commit.
    with sessions() as session:
        # Só a transcrição sobrou na Empresa de teste.
        left = session.scalars(select(BronzeItem).where(BronzeItem.company_id == EMPRESA)).all()
        # Uma.
        assert [i.source for i in left] == [SourceKind.MEET_TRANSCRIPT]
        # Ela perdeu a ligação com a reunião da agenda, que saiu.
        assert left[0].meeting_id is None and _n(session, Meeting) == 0
        # A reunião ao vivo e o trecho ficam.
        assert _n(session, LiveMeeting) == 1 and _n(session, TranscriptSegment) == 1
        # Derivados saíram.
        for model in (Fact, Alert, EmailDraft, ItemClassification, TaggedItem, MeetingAttendee):
            # Nenhuma linha.
            assert _n(session, model) == 0, model.__name__
        # Coisas da conta saíram.
        for model in (CreatedEvent, Briefing, DriveItem, DriveFolder, GmailLabelTag):
            # Nenhuma linha.
            assert _n(session, model) == 0, model.__name__
        # Rodadas de coleta da conta.
        assert _n(session, IngestionRun) == 0
        # Cadastros ficam.
        for model in (Project, Stakeholder, AlertRule):
            # Uma linha cada.
            assert _n(session, model) == 1, model.__name__
        # Tags: a "urgente" e a do projeto (todo projeto ganha a sua).
        assert _n(session, Tag) == 2
        # Só o token antigo saiu: a Empresa está livre para a conta nova.
        assert session.scalars(select(OAuthToken.account_email)).all() == [OTHER]
        # A outra Empresa está intacta.
        assert _n(session, BronzeItem, files["other"]) == 1 and _n(session, Attachment) == 1
        # O log de auditoria registrou.
        log = session.scalar(select(AuditLog).where(AuditLog.action == "conta_google_apagada"))
        # Com as contagens.
        assert log.target == OLD and log.details["apagado"]["e-mails"] == 1
    # Disco: .eml e planilha saíram; o PDF (da outra Empresa) e a transcrição ficam.
    assert store.size(files["eml"]) == 0 and store.size(files["drive"]) == 0
    # Ficam.
    assert store.size(files["pdf"]) > 0 and store.size(files["vtt"]) > 0


# Escopo "empresa": também as transcrições e as reuniões ao vivo.
def test_execute_company_scope(sessions, store):
    # Uma sessão.
    with sessions() as session:
        # Monta.
        files = _world(session, store)
        # Apaga.
        execute(session, store, OLD, "empresa", confirm=OLD)
    # Sessão nova.
    with sessions() as session:
        # Nada de conteúdo na Empresa de teste.
        assert _n(session, BronzeItem, EMPRESA) == 0
        # Nem reuniões ao vivo e trechos.
        assert _n(session, LiveMeeting) == 0 and _n(session, TranscriptSegment) == 0
        # Cadastros ficam.
        assert _n(session, Project) == 1 and _n(session, Stakeholder) == 1
        # A outra Empresa está intacta.
        assert _n(session, BronzeItem, files["other"]) == 1
    # O arquivo da transcrição saiu também; o PDF compartilhado fica.
    assert store.size(files["vtt"]) == 0 and store.size(files["pdf"]) > 0


# Sem a confirmação certa (ou com a conta errada), nada é apagado.
def test_refuses_without_confirmation(sessions, store):
    # Uma sessão.
    with sessions() as session:
        # Monta.
        _world(session, store)
        # Confirmação com outra conta.
        with pytest.raises(CleanupError, match="Confirmação diferente"):
            # Tenta.
            execute(session, store, OLD, "conta", confirm=OTHER)
        # Conta que não está conectada.
        with pytest.raises(CleanupError, match="não está conectada"):
            # Tenta.
            plan(session, store, "nada@gmail.com", "conta")
        # Escopo desconhecido.
        with pytest.raises(CleanupError, match="Escopo inválido"):
            # Tenta.
            plan(session, store, OLD, "tudo")
        # Desfaz qualquer coisa pendente.
        session.rollback()
    # Sessão nova: tudo continua lá.
    with sessions() as session:
        # Itens e tokens.
        assert _n(session, BronzeItem) == 4 and _n(session, OAuthToken) == 2


# O comando de terminal: sem --executar só mostra; com --executar e a confirmação, apaga.
def test_cli(sessions, store, monkeypatch, capsys):
    # A pasta de arquivos do teste no lugar da do servidor.
    monkeypatch.setattr(get_settings(), "data_dir", str(store.root.parent))
    # Uma sessão.
    with sessions() as session:
        # Monta.
        _world(session, store)
    # Só o levantamento.
    cli_main(["apagar-conta-google", "--conta", OLD])
    # O que apareceu.
    out = capsys.readouterr().out
    # Mostra o levantamento e avisa que nada foi apagado.
    assert "SERIA APAGADO" in out and "Nada foi apagado" in out
    # Confirmação errada: sai com erro.
    with pytest.raises(SystemExit):
        # Tenta.
        cli_main(["apagar-conta-google", "--conta", OLD, "--executar", "--confirmo", "x@y.com"])
    # Com a confirmação certa.
    cli_main(["apagar-conta-google", "--conta", OLD, "--executar", "--confirmo", OLD])
    # O que apareceu.
    out = capsys.readouterr().out
    # Apagou.
    assert "APAGADO:" in out and "livre para conectar a conta nova" in out
    # Sessão nova: o token saiu.
    with sessions() as session:
        # Só a outra conta.
        assert session.scalars(select(OAuthToken.account_email)).all() == [OTHER]
