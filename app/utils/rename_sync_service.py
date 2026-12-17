import io
import logging
import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from google.cloud import storage
from app.models import db, KnowledgeDocument
from app.utils import rpasei
from app.utils.gcs_utils import upload_file_to_gcs

logger = logging.getLogger(__name__)
TZ_RECIFE = ZoneInfo("America/Recife")
TARGET_GCS_PATH = "base_conhecimento/RENAME_em_tempo_real.pdf"


#Busca o registro ativo da RENAME na Base de Conhecimento.
def get_documento_rename_ativo() -> KnowledgeDocument | None:
    return KnowledgeDocument.query.filter(
        KnowledgeDocument.is_active == True,
        db.or_(
            KnowledgeDocument.filename.ilike("%rename%"),
            KnowledgeDocument.titulo.ilike("%rename%"),
        ),
    ).order_by(KnowledgeDocument.updated_at.desc()).first()

#Retorna a data e hora formatadas da última atualização da RENAME.
def obter_info_atualizacao_rename() -> dict:
    doc = get_documento_rename_ativo()
    if not doc or not doc.updated_at:
        return {
            "atualizada_em_texto": None,
            "atualizada_em_iso": None,
        }

    dt = doc.updated_at
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt_local = dt.astimezone(TZ_RECIFE)

    return {
        "atualizada_em_texto": dt_local.strftime("%d/%m/%Y às %H:%M"),
        "atualizada_em_iso": dt_local.isoformat(),
    }

#Remove do GCS o arquivo anterior da RENAME caso estivesse salvo com outro nome.
def _remover_blob_antigo_se_diferente(old_path: str | None, new_path: str):
    if not old_path or old_path == new_path:
        return
    try:
        bucket_name = os.getenv("GCS_BUCKET_NAME", "ses-farmacia")
        client = storage.Client()
        blob = client.bucket(bucket_name).blob(old_path)
        if blob.exists():
            blob.delete()
            logger.info(f"Arquivo antigo da RENAME removido do GCS: {old_path}")
    except Exception as e:
        logger.warning(f"Não foi possível remover o arquivo antigo {old_path} no GCS: {e}")

#Executa o RPA da RENAME, substitui a versão anterior no GCS/Banco e limpa caches.
def sincronizar_rename_diaria() -> dict:
    resultado = rpasei.baixar_rename_tempo_real()
    if resultado.get("status") != "ok":
        msg = resultado.get("mensagem", "Falha desconhecida no RPA da RENAME.")
        logger.error(f"Sincronização RENAME falhou: {msg}")
        return {"status": "erro", "mensagem": msg}

    file_bytes = resultado["bytes"]
    filename = resultado.get("filename", "RENAME_em_tempo_real.pdf")
    mime_type = resultado.get("mime_type", "application/pdf")

    try:
        file_stream = io.BytesIO(file_bytes)
        gcs_path = upload_file_to_gcs(
            file_stream,
            TARGET_GCS_PATH,
            content_type=mime_type,
        )

        agora = datetime.now(timezone.utc)
        doc_rename = get_documento_rename_ativo()

        if doc_rename:
            caminho_anterior = doc_rename.file_path
            doc_rename.filename = filename
            doc_rename.file_path = gcs_path
            doc_rename.file_size = len(file_bytes)
            doc_rename.mime_type = mime_type
            doc_rename.updated_at = agora
            _remover_blob_antigo_se_diferente(caminho_anterior, gcs_path)
        else:
            doc_rename = KnowledgeDocument(
                titulo="RENAME - Relação Nacional de Medicamentos Essenciais (Tempo Real)",
                descricao="Atualização automática diária extraída do painel RENAME em tempo real.",
                categoria="Norma Técnica",
                filename=filename,
                file_path=gcs_path,
                file_size=len(file_bytes),
                mime_type=mime_type,
                created_by="rotina_automatica_rename",
            )
            doc_rename.updated_at = agora
            db.session.add(doc_rename)

        db.session.commit()

        from app.utils.adk_resumo_service import AdkResumoService
        AdkResumoService._cached_knowledge_blobs = None
        AdkResumoService._cache_timestamp = 0.0

        info = obter_info_atualizacao_rename()
        logger.info(f"✓ RENAME atualizada na Base de Conhecimento em {info['atualizada_em_texto']}.")
        return {"status": "ok", **info}

    except Exception as e:
        db.session.rollback()
        logger.error(f"Erro ao salvar nova RENAME no banco/GCS: {e}")
        return {"status": "erro", "mensagem": str(e)}