import os
import re
import queue
import threading
import base64
import io
import uuid
import traceback
import logging
import json
import fitz

from flask import Blueprint, jsonify, request, current_app, make_response, send_file
from flask_jwt_extended import jwt_required, get_jwt_identity
from sqlalchemy import func, case
from sqlalchemy.exc import IntegrityError
from google.cloud import storage
from datetime import datetime, timedelta, date

from app.models import Remetente, ResumoTecnicoVersion, User, Role
from app.models import db, ProcessoSEI
from app.utils.decorators import role_required
from app.utils.gcs_utils import upload_file_to_gcs
from app.utils import rpasei
from app.utils.task_distribution import (
    get_usuarios_elegiveis,
    selecionar_usuario_menor_carga,
    resolver_responsavel_por_sei,
    distribuir_processos_sem_responsavel,
)

processos_bp = Blueprint("processos", __name__, url_prefix="/processos")

# Queue-based sequential background analysis worker
analysis_queue = queue.Queue()
worker_started = False
worker_lock = threading.Lock()
_rehydration_completed = False
_rehydration_lock = threading.Lock()

def rehydrate_pending_analysis(app, force: bool = False):
    """Enfileira processos pendentes ou interrompidos de análise após reinicialização do sistema."""
    global _rehydration_completed
    if app.config.get("TESTING") and not force:
        return None
    with _rehydration_lock:
        if _rehydration_completed and not force:
            return None
        _rehydration_completed = True

    try:
        with app.app_context():
            from app.models import ResumoBatchRun
            from app.routes.mock_data import _finish_interrupted_runs_on_startup

            # 1. Marca execuções batch ativas anteriores (running, cancel_requested) como interrompidas
            _finish_interrupted_runs_on_startup()

            # 2. Processos que foram interrompidos em 'Processando' durante a queda do servidor:
            # Em vez de marcar como falha, reverte para 'Pendente' para que sejam reprocessados
            interrompidos = ProcessoSEI.query.filter(
                ProcessoSEI.status_processamento == "Processando",
                (ProcessoSEI.minuta.is_(None) | (ProcessoSEI.minuta == "") | (ProcessoSEI.status != "Concluído"))
            ).all()
            for p in interrompidos:
                p.status_processamento = "Pendente"
                p.erro_processamento = None
            if interrompidos:
                db.session.commit()
                print(f"Background worker: {len(interrompidos)} processo(s) interrompido(s) redefinido(s) para 'Pendente'.")

            # 3. Enfileira todos os processos pendentes (tenham PDF ou precisem de extração RPA)
            pendentes = ProcessoSEI.query.filter(
                ProcessoSEI.status_processamento == "Pendente",
                (ProcessoSEI.minuta.is_(None) | (ProcessoSEI.minuta == "") | (ProcessoSEI.status != "Concluído"))
            ).order_by(ProcessoSEI.id.asc()).all()

            batch_run = None
            if pendentes:
                # Reutiliza ResumoBatch de reidratação se já houver um ativo no banco
                batch_run = ResumoBatchRun.query.filter_by(
                    trigger_type="reidratação",
                    status="running"
                ).first()

                if not batch_run:
                    batch_run = ResumoBatchRun(
                        triggered_by="sistema",
                        trigger_type="reidratação",
                        status="running",
                        total_seis=len(pendentes),
                    )
                    batch_run.append_log(
                        "info",
                        f"Execução de reidratação iniciada para registrar {len(pendentes)} processo(s) pendente(s) após reinicialização do sistema.",
                    )
                    db.session.add(batch_run)
                    db.session.commit()
                    print(f"Background worker: Novo ResumoBatch #{batch_run.id} iniciado para reidratação de {len(pendentes)} processo(s).")
                else:
                    batch_run.total_seis = len(pendentes)
                    db.session.commit()
                    print(f"Background worker: Reutilizando ResumoBatch #{batch_run.id} de reidratação existente.")

            batch_run_id = batch_run.id if batch_run else None
            for p in pendentes:
                analysis_queue.put((app, p.id, False, 0, batch_run_id))

            if pendentes:
                print(f"Background worker: {len(pendentes)} processo(s) pendente(s) enfileirado(s) para análise.")

            return batch_run
    except Exception as exc:
        print(f"Aviso ao reidratar fila de análise: {exc}")
        return None


def start_worker_thread(app=None):
    global worker_started
    with worker_lock:
        if not worker_started:
            t = threading.Thread(target=_worker_loop, daemon=True)
            t.start()
            worker_started = True
            print("Background analysis worker thread spawned.")
            if app:
                rehydrate_pending_analysis(app)

def _worker_loop():
    while True:
        item = analysis_queue.get()
        try:
            # Desempacota app, processo_id, apenas_minuta, retry_count e batch_run_id
            batch_run_id = None
            if len(item) == 5:
                app, processo_id, apenas_minuta, retry_count, batch_run_id = item
            elif len(item) == 4:
                app, processo_id, apenas_minuta, retry_count = item
            elif len(item) == 3:
                app, processo_id, apenas_minuta = item
                retry_count = 0
            else:
                app, processo_id = item
                apenas_minuta = False
                retry_count = 0

            with app.app_context():
                _process_queued_analysis(processo_id, apenas_minuta, retry_count=retry_count, batch_run_id=batch_run_id)
        except Exception as e:
            print(f"Error processing queued analysis task: {e}")
            traceback.print_exc()
        finally:
            analysis_queue.task_done()


def _resolve_pdf_uri(processo: ProcessoSEI) -> str | None:
    if not processo.arquivoPdf:
        return None

    bucket_name = os.getenv("GCS_BUCKET_NAME")
    if processo.arquivoPdf.startswith("gs://"):
        return processo.arquivoPdf
    if bucket_name:
        return f"gs://{bucket_name}/{processo.arquivoPdf}"
    return processo.arquivoPdf


def _download_pdf_bytes(file_uri: str) -> bytes:
    if file_uri.startswith("gs://"):
        parts = file_uri[5:].split("/", 1)
        if len(parts) != 2 or not parts[1]:
            raise ValueError("URI GCS do PDF invalida.")

        bucket_name, blob_name = parts
        storage_client = storage.Client()
        bucket = storage_client.bucket(bucket_name)
        blob = bucket.blob(blob_name)
        return blob.download_as_bytes()

    if os.path.exists(file_uri):
        with open(file_uri, "rb") as file:
            return file.read()

    raise FileNotFoundError("Arquivo PDF nao encontrado para OCR.")

def _detect_has_images(pdf_bytes: bytes) -> bool:
    """Retorna True se o PDF contém páginas predominantemente baseadas em imagem."""
    try:
        with fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
            for page in doc:
                # Conta imagens na página
                images = page.get_images(full=True)
                # Se há pouco texto nativo e imagens, considera como PDF baseado em imagem
                text = page.get_text().strip()
                if images and len(text) < 350:
                    return True
        return False
    except Exception:
        return False

def _extract_process_text_once(
    processo: ProcessoSEI,
    file_uri: str | None = None,
    mime_type: str = "application/pdf",
):
    from app.utils.document_ai_ocr_service import DocumentAiOcrService

    file_uri = file_uri or _resolve_pdf_uri(processo)
    if not file_uri:
        raise ValueError("Processo sem arquivo PDF para OCR.")

    pdf_bytes = _download_pdf_bytes(file_uri)

    # Detecta se o PDF contém imagens e atualiza o processo
    if _detect_has_images(pdf_bytes):
        processo.alerta_ocr = True
        db.session.commit()

    extraction = DocumentAiOcrService.extract_text_with_fallback(
        pdf_bytes,
        mime_type=mime_type,
    )
    print(
        f"Async worker: OCR extraiu {extraction.text_chars} caracteres do processo SEI {processo.numero} (ID={processo.id})."
    )
    return extraction


def _normalize_chat_payload(data):
    raw_messages = data.get("messages") or []
    messages = []

    if isinstance(raw_messages, list):
        for item in raw_messages:
            if not isinstance(item, dict):
                continue
            role = str(item.get("role") or "user").lower()
            content = item.get("content")

            content = str(content or "").strip()
            if not content:
                continue
            if role == "assistant":
                role = "assistant"
            elif role == "system":
                continue
            else:
                role = "user"
            messages.append({"role": role, "content": content})

    pergunta = str(data.get("message") or "").strip()
    if not pergunta and messages and messages[-1]["role"] == "user":
        pergunta = messages[-1]["content"]
        messages = messages[:-1]

    return messages[-20:], pergunta


def _get_chat_knowledge_files(processo: ProcessoSEI):
    raw_files = processo.jurisprudenciasSugeridas or []
    if not isinstance(raw_files, list):
        return []
    return [str(item).strip() for item in raw_files if str(item or "").strip()][:10]


def _minuta_em_processamento(processo):
    return str(processo.status_processamento or "").strip().lower() in {
        "pendente", "processando", "em análise", "em_analise", "analisando",
        "análise em andamento", "running", "pending", "queued",
    }


def _build_chat_knowledge_context(gemini_service, query, selected_files):
    if not selected_files:
        return ""
    try:
        result = gemini_service.rag.rag(
            query=query,
            selected_files=selected_files,
            top_k=8,
        )
        return ((result or {}).get("context") or "").strip()
    except Exception as exc:
        logging.warning("Falha ao recuperar contexto da base de conhecimento para o chat: %s", exc)
        return ""


def _build_processo_chat_prompt(
    processo: ProcessoSEI,
    pergunta: str,
    conversa: list[dict] | None = None,
    knowledge_base_files: list[str] | None = None,
    knowledge_context: str | None = None,
    minuta_atual: str | None = None,
) -> str:
    active_version = ResumoTecnicoVersion.query.filter_by(
        sei_id=str(processo.id),
        is_active=True,
    ).first()

    contexto = {
        "numero_sei": processo.numero,
        "assunto": processo.assunto,
        "partes": processo.partes,
        "status": processo.status,
        "prioridade": processo.prioridade,
        "resumo": processo.resumo,
        "resumo_tecnico": active_version.payload if active_version else None,
        "minuta": minuta_atual if minuta_atual is not None else processo.minuta or processo.iaSugestao or (active_version.minuta if active_version else None),
        "arquivos_base_conhecimento": knowledge_base_files or [],
    }
    historico = "\n".join(
        f"{item['role']}: {item['content']}" for item in (conversa or [])
    ) or "Sem historico anterior."
    knowledge_context = (knowledge_context or "").strip() or "Nenhum trecho recuperado."

    return f"""Voce e um assistente para consulta de processos SEI da Secretaria de Saude.
Responda de forma objetiva, somente com base no contexto abaixo. Se a informacao nao estiver no processo nem nos arquivos escolhidos da base de conhecimento, diga que nao consta nos dados disponiveis.

CONTEXTO DO PROCESSO:
{json.dumps(contexto, ensure_ascii=False, default=str)}

TRECHOS DOS ARQUIVOS ESCOLHIDOS DA BASE DE CONHECIMENTO:
{knowledge_context}

HISTORICO DA CONVERSA:
{historico}

PERGUNTA:
{pergunta}
"""


def _execute_analise_processo(
    processo: ProcessoSEI,
    apenas_minuta: bool = False,
    process_text: str | None = None,
) -> None:
    import json
    from app.utils.gemini_service import GeminiService
    from app.utils.resumo_service import ResumoService 
    from app.utils.support_document_service import SupportDocumentService 

    file_uri = _resolve_pdf_uri(processo)
    mime_type = "application/pdf"
            
    gemini_service = GeminiService() 

    #Fluxo 1: Apenas minuta.
    if apenas_minuta:
        print(f"Async worker: Executando APENAS geração de minuta para processo SEI {processo.numero} (ID={processo.id})")
        
        #Recupera o resumo técnico salvo no banco.
        resumo_salvo = processo.resumo
        
        #Verifica se o resumo está realmente vazio.
        is_empty = False
        if not resumo_salvo:
            is_empty = True
        elif isinstance(resumo_salvo, dict) and len(resumo_salvo) == 0:
            is_empty = True
        elif isinstance(resumo_salvo, str) and resumo_salvo.strip() == "":
            is_empty = True
            
        if is_empty:
            print("Aviso: O resumo técnico está vazio no banco. Alternando automaticamente para o fluxo COMPLETO.")
            apenas_minuta = False #Fluxo 2.
        else:
            #Extrai para uam string JSON.
            try:
                if isinstance(resumo_salvo, dict):
                    resumo_json = json.dumps(resumo_salvo, ensure_ascii=False)
                elif isinstance(resumo_salvo, str):
                    resumo_json = resumo_salvo
                else:
                    resumo_json = str(resumo_salvo)
            except Exception as converr:
                print(f"DEBUG: Falha suave ao converter o resumo: {converr}. Usando str().")
                resumo_json = str(resumo_salvo)
                
            if "error" in resumo_json.lower() or "falha" in resumo_json.lower():
                 print(f"Aviso: O resumo em banco contém palavras-chave de erro. Tentando gerar minuta assim mesmo.")

            # Tenta gerar minuta via Google ADK
            minuta_text = None
            try:
                from app.utils.adk_resumo_service import AdkResumoService
                logging.info(f"[PIPELINE_MOTOR: GOOGLE_ADK] Iniciando geração exclusiva de minuta via AdkResumoService para processo {processo.id} ({processo.numero})")
                minuta_text = AdkResumoService().generate_minuta_only(
                    resumo_tecnico_json=resumo_json,
                    numero_sei=processo.numero,
                )
                if minuta_text:
                    logging.info(f"[PIPELINE_MOTOR: GOOGLE_ADK] Minuta gerada com sucesso via Google ADK para processo {processo.id} ({processo.numero})")
            except Exception as adk_minuta_err:
                logging.warning(f"[PIPELINE_FALLBACK: ADK -> LEGADO] Falha no AdkResumoService para processo {processo.id} ({processo.numero}): {adk_minuta_err}. Acionando pipeline legado...")
                print(f"[PIPELINE_FALLBACK: ADK -> LEGADO] Falha no ADK minuta, acionando fallback legado: {adk_minuta_err}")

            if not minuta_text:
                logging.info(f"[PIPELINE_MOTOR: LEGADO] Gerando minuta via GeminiService (pipeline legado) para processo {processo.id} ({processo.numero})")
                minuta_text = gemini_service.generate_minuta_only(
                    resumo_tecnico_json=resumo_json,
                    numero_sei=processo.numero,
                )
                if minuta_text:
                    logging.info(f"[PIPELINE_MOTOR: LEGADO] Minuta gerada com sucesso via GeminiService (pipeline legado) para processo {processo.id} ({processo.numero})")
            
            if not minuta_text:
                raise ValueError("O Gemini retornou uma resposta vazia na geração exclusiva da minuta.")
                
            processo.iaSugestao = minuta_text
            processo.minuta = minuta_text 
            
            return

    #Fluxo 2: Resumo + Minuta.
    print(f"Async worker: Executando fluxo COMPLETO para processo SEI {processo.numero} (ID={processo.id})")

    if process_text:
        print(f"Async worker: Reutilizando texto OCRizado previamente para processo SEI {processo.numero} (ID={processo.id}).")
    else:
        try:
            extraction = _extract_process_text_once(processo, file_uri=file_uri, mime_type=mime_type)
            process_text = extraction.text if extraction else ""
        except Exception as extract_err:
            print(f"Aviso: Falha na extração de texto do PDF para o processo {processo.id}: {extract_err}. Prosseguindo sem texto extraído localmente.")
            process_text = ""
    
    # Tentativa de análise unificada e ágil via Google ADK
    adk_success = False
    if process_text:
        try:
            from app.utils.adk_resumo_service import AdkResumoService
            logging.info(f"[PIPELINE_MOTOR: GOOGLE_ADK] Iniciando fluxo completo (resumo + minuta) via AdkResumoService para processo {processo.id} ({processo.numero})")
            adk_service = AdkResumoService()
            adk_payload = adk_service.generate_resumo(
                process_text=process_text,
                include_minuta=True,
                numero_sei=processo.numero,
            )
            minuta_gerada = (adk_payload or {}).get("minuta") or (adk_payload or {}).get("minuta_parecer")
            if adk_payload and minuta_gerada:
                processo.iaSugestao = minuta_gerada
                processo.minuta = minuta_gerada
                processo.resumo = json.dumps(adk_payload, ensure_ascii=False)
                processo.status = "Pré-análise"

                insumo = adk_payload.get("insumo_parecer", {})
                raw_conf = str(insumo.get("nivel_confianca", "0.75")).lower()
                conf_map = {"alto": 0.90, "alta": 0.90, "médio": 0.75, "medio": 0.75, "média": 0.75, "media": 0.75, "baixo": 0.50, "baixa": 0.50}
                if raw_conf in conf_map:
                    processo.iaConfidence = conf_map[raw_conf]
                else:
                    try:
                        processo.iaConfidence = float(raw_conf)
                    except ValueError:
                        processo.iaConfidence = 0.75
                processo.jurisprudenciasSugeridas = adk_payload.get("fontes_consultadas", [])

                if adk_payload.get("complexidade"):
                    processo.complexidade = adk_payload["complexidade"]
                if adk_payload.get("complexidade_justificativa"):
                    processo.complexidade_justificativa = adk_payload["complexidade_justificativa"]
                if adk_payload.get("alerta_ocr"):
                    processo.alerta_ocr = True

                assunto_med = adk_payload.get("resumo_processo", {}).get("medicamento_solicitado")
                if assunto_med and assunto_med != "não informado":
                    processo.assunto = f"Solicitação de {assunto_med}"

                adk_success = True
                logging.info(f"[PIPELINE_MOTOR: GOOGLE_ADK] Fluxo completo (resumo + minuta) concluído com sucesso via Google ADK para processo {processo.id} ({processo.numero})")
                print(f"[PIPELINE_MOTOR: GOOGLE_ADK] Análise unificada via Google ADK concluída com sucesso para processo SEI {processo.numero} (ID={processo.id}).")
        except Exception as adk_exc:
            logging.warning(f"[PIPELINE_FALLBACK: ADK -> LEGADO] Falha no AdkResumoService para processo {processo.id} ({processo.numero}): {adk_exc}. Executando pipeline legado...")
            print(f"[PIPELINE_FALLBACK: ADK -> LEGADO] Falha no AdkResumoService para processo SEI {processo.numero} (ID={processo.id}): {adk_exc}. Executando fallback legado...")

    # Fallback legado caso o ADK falhe ou não haja texto pré-extraído
    if not adk_success:
        logging.info(f"[PIPELINE_MOTOR: LEGADO] Executando análise completa e geração de minuta via GeminiService (pipeline legado) para processo {processo.id} ({processo.numero})")
        result = gemini_service.generate_response_with_file(
            file_uri=file_uri,
            mime_type=mime_type,
            process_text=process_text,
            numero_sei=processo.numero,
        ) 
            
        if not result or not result.get("text"):
            raise ValueError("O Gemini retornou uma resposta vazia na análise da minuta.")
            
        processo.iaSugestao = result["text"] 
        processo.minuta = result["text"] 
        
        processo.iaConfidence = result["confidence"] 
        processo.jurisprudenciasSugeridas = result["files"] 
        processo.status = "Pré-análise"
        if result.get("assunto"):
            processo.assunto = result["assunto"]
        if result.get("complexidade"):
            processo.complexidade = result["complexidade"]
        if result.get("complexidade_justificativa"):
            processo.complexidade_justificativa = result["complexidade_justificativa"]
        if result.get("alerta_ocr"):
            processo.alerta_ocr = True

        # Geração do resumo estruturado no fallback legado
        try:
            if process_text:
                support_context = SupportDocumentService().build_context(max_trechos_suporte=12) 
                resumo_service = ResumoService(gemini_service=gemini_service) 
                resumo_payload = resumo_service.generate_resumo(
                    process_text=process_text,
                    support_context=support_context,
                    include_minuta=True 
                )
                processo.resumo = json.dumps(resumo_payload, ensure_ascii=False)
            else:
                processo.resumo = json.dumps({"error": "Arquivo PDF não pôde ser lido para geração do resumo."}, ensure_ascii=False)
        except Exception as e:
            processo.resumo = json.dumps({"error": f"Falha ao gerar resumo: {str(e)}"}, ensure_ascii=False)

        logging.info(f"[PIPELINE_MOTOR: LEGADO] Fluxo completo concluído com sucesso via GeminiService (pipeline legado) para processo {processo.id} ({processo.numero})")

def _process_queued_analysis(processo_id: int, apenas_minuta: bool = False, retry_count: int = 0, max_retries: int = 2, batch_run_id: int | None = None):
    import inspect
    import time
    from app.models import db, ProcessoSEI, ResumoBatchRun
    from app.routes.mock_data import _persist_generated_resumo

    processo = db.session.get(ProcessoSEI, processo_id)
    if not processo:
        print(f"Async worker: Process {processo_id} not found in database.")
        return

    # Se já foi concluído por outra rotina (ex: batch em paralelo), não refaz
    if processo.status_processamento == "Concluído" and processo.minuta and not apenas_minuta:
        print(f"Async worker: Processo SEI {processo.numero} (ID={processo_id}) já está concluído. Pulando.")
        return

    # Marca imediatamente como Processando no banco de dados para refletir no frontend
    processo.status_processamento = "Processando"
    processo.erro_processamento = None
    db.session.commit()

    if batch_run_id:
        batch_run = db.session.get(ResumoBatchRun, batch_run_id)
        if batch_run:
            if batch_run.status == "cancel_requested":
                batch_run.finish("canceled", "Execução de reidratação suspensa por solicitação do usuário.")
                batch_run.append_log("warning", f"Execução suspensa antes do processo {processo.numero}.")
                db.session.commit()
                return
            batch_run.append_log("info", f"Iniciando processamento do processo SEI {processo.numero} (ID={processo_id}).")
            db.session.commit()

    print(f"Async worker: Iniciando processamento do processo SEI {processo.numero} (ID={processo_id}) (tentativa {retry_count + 1}/{max_retries + 1}). Apenas_minuta={apenas_minuta}")
    logging.info(f"Async worker: Iniciando processamento do processo SEI {processo.numero} (ID={processo_id})")
    start_time = time.time()
    ocr_cache = {}

    try:
        # Garante que o processo possui o PDF anexado; se não tiver, tenta extrair via RPA
        if not processo.arquivoPdf:
            print(f"Async worker: Processo SEI {processo.numero} (ID={processo_id}) não possui PDF. Tentando obter documentos via RPA...")
            from app.routes.mock_data import download_and_upload_sei_pdf
            pdf_ok, pdf_res = download_and_upload_sei_pdf(processo)
            if not pdf_ok:
                raise ValueError(f"Não foi possível obter o PDF do processo no SEI: {pdf_res}")
            print(f"Async worker: PDF obtido com sucesso via RPA para processo SEI {processo.numero} (ID={processo_id}): {pdf_res}")

        # Geração do Resumo (Só faz se NÃO for apenas_minuta)
        if not apenas_minuta:
            try:
                persist_params = inspect.signature(_persist_generated_resumo).parameters
                if "process_text" in persist_params:
                    extraction = _extract_process_text_once(processo)
                    if extraction and extraction.text:
                        ocr_cache["text"] = extraction.text
                        ocr_cache["text_chars"] = extraction.text_chars

                sei_dict = processo.to_dict()
                persist_kwargs = {}
                if "ocr_text_out" in persist_params:
                    persist_kwargs["ocr_text_out"] = ocr_cache
                if "process_text" in persist_params:
                    persist_kwargs["process_text"] = ocr_cache.get("text")
                if "batch_run_id" in persist_params and batch_run_id:
                    persist_kwargs["batch_run_id"] = batch_run_id
                
                _persist_generated_resumo(sei_dict, "sistema", "reidratação" if batch_run_id else "automático", **persist_kwargs)
                db.session.commit()
                print(f"Async worker: Resumo gerado e versionado para o processo SEI {processo.numero} (ID={processo_id}).")
            except Exception as resumo_err:
                db.session.rollback()
                print(f"Aviso: Erro na persistência do resumo batch para o processo SEI {processo.numero} (ID={processo_id}): {resumo_err}")

        # Chamada única e centralizada para a análise (Fluxo Completo ou Apenas Minuta)
        with db.session.no_autoflush:
            _execute_analise_processo(
                processo,
                apenas_minuta=apenas_minuta,
                process_text=ocr_cache.get("text"),
            )

        # Atualiza status para Concluído.
        processo.atualizar_prioridade()
        duration = int(round(time.time() - start_time))
        processo.tempo_analise = duration
        processo.status_processamento = "Concluído"
        processo.erro_processamento = None
        db.session.commit()
        print(f"Async worker: Processamento FINALIZADO com sucesso em {duration}s para o processo SEI {processo.numero} (ID={processo_id}). Status marcado como Concluído.")
        logging.info(f"Async worker: Processamento FINALIZADO com sucesso em {duration}s para o processo SEI {processo.numero} (ID={processo_id}). Status marcado como Concluído.")

        if batch_run_id:
            try:
                batch_run = db.session.get(ResumoBatchRun, batch_run_id)
                if batch_run and batch_run.status == "running":
                    sei_ids = batch_run.sei_ids
                    p_ident = str(processo.id)
                    if p_ident not in sei_ids:
                        sei_ids.append(p_ident)
                        batch_run.sei_ids = sei_ids
                    batch_run.generated_count = len(sei_ids)
                    batch_run.append_log("success", f"Resumo gerado para o processo SEI {processo.numero}.")
                    if batch_run.generated_count + batch_run.failed_count >= batch_run.total_seis:
                        final_status = "failed" if (batch_run.failed_count > 0 and batch_run.generated_count == 0) else "success"
                        batch_run.finish(final_status)
                        batch_run.append_log(
                            "success" if final_status == "success" else "error",
                            f"Execução de reidratação finalizada: {batch_run.generated_count} resumo(s) gerado(s), {batch_run.failed_count} falha(s)."
                        )
                    db.session.commit()
            except Exception as batch_update_err:
                print(f"Aviso ao atualizar ResumoBatchRun #{batch_run_id}: {batch_update_err}")

    except Exception as e:
        db.session.rollback()
        proc_num = processo.numero if processo else processo_id
        print(f"Async worker: Erro durante análise do processo SEI {proc_num} (ID={processo_id}): {e}")
        traceback.print_exc()

        if retry_count < max_retries:
            wait_time = (retry_count + 1) * 5
            print(f"Async worker: Tentativa {retry_count + 1}/{max_retries + 1} falhou para o processo SEI {proc_num} (ID={processo_id}). Tentando novamente em {wait_time}s...")
            time.sleep(wait_time)
            analysis_queue.put((current_app._get_current_object(), processo_id, apenas_minuta, retry_count + 1, batch_run_id))
            return

        try:
            processo = db.session.get(ProcessoSEI, processo_id)
            if processo:
                processo.status_processamento = "Falhou"
                processo.status = "Falha na análise" # Status para o frontend.
                processo.erro_processamento = str(e) # Salva o erro exato.
                db.session.commit()
                print(f"Async worker: Processo SEI {processo.numero} (ID={processo_id}) marcado como Falhou no banco após {max_retries + 1} tentativas.")

            if batch_run_id:
                try:
                    batch_run = db.session.get(ResumoBatchRun, batch_run_id)
                    if batch_run and batch_run.status == "running":
                        batch_run.failed_count += 1
                        batch_run.append_log("error", f"Falha no processamento do processo SEI {proc_num}: {e}")
                        if batch_run.generated_count + batch_run.failed_count >= batch_run.total_seis:
                            final_status = "failed" if batch_run.generated_count == 0 else "success"
                            batch_run.finish(final_status)
                            batch_run.append_log(
                                "error" if final_status == "failed" else "warning",
                                f"Execução de reidratação finalizada: {batch_run.generated_count} resumo(s) gerado(s), {batch_run.failed_count} falha(s)."
                            )
                        db.session.commit()
                except Exception as batch_err:
                    print(f"Aviso ao registrar falha em ResumoBatchRun #{batch_run_id}: {batch_err}")
        except Exception as inner_ex:
            db.session.rollback()
            print(f"Async worker: Failed to write failure status to DB for process {processo_id}: {inner_ex}")



# ---------------------------------------------------------------------------
# Processos SEI - Endpoints
# ---------------------------------------------------------------------------

#Paginação
@processos_bp.route("/", methods=["GET"])
@jwt_required()
@role_required(["analyst", "admin"])
def list_processos():
    fetch_all = request.args.get('all', 'false').lower() == 'true'
    
    #Busca todos os processos do banco de dados
    processos = ProcessoSEI.query.all()
    

    if fetch_all:
        output = [p.to_dict() for p in processos]
        return jsonify({
            "processos": output,
            "total": len(output),
            "pages": 1,
            "current_page": 1,
            "per_page": len(output)
        }), 200

    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 10, type=int)

    total_items = len(processos)
    total_pages = (total_items + per_page - 1) // per_page  
    inicio = (page - 1) * per_page
    fim = inicio + per_page
    
    paginacao_items = processos[inicio:fim]
    output = [p.to_dict() for p in paginacao_items]

    return jsonify({
        "processos": output,
        "total": total_items,
        "pages": total_pages,
        "current_page": page,
        "per_page": per_page
    }), 200


@processos_bp.route('/<int:processo_id>', methods=['GET'])
@jwt_required()
@role_required(["analyst", "admin"])
def get_processo(processo_id):
    # Retorna um processo específico pelo ID
    processo = db.session.get(ProcessoSEI, processo_id)
    if not processo:
        return jsonify({'msg': 'Processo não encontrado'}), 404
    return jsonify(processo.to_dict()), 200


@processos_bp.route('/<int:processo_id>/chat', methods=['POST'])
@jwt_required()
@role_required(["analyst", "admin"])
def chat_processo(processo_id):
    processo = db.session.get(ProcessoSEI, processo_id)
    if not processo:
        return jsonify({'msg': 'Processo não encontrado'}), 404

    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "Envie um objeto JSON válido."}), 400
    conversa, pergunta = _normalize_chat_payload(data)
    if not pergunta:
        return jsonify({"error": "Informe a pergunta."}), 400

    from app.utils.gemini_service import GeminiService
    from app.utils.chat_minuta_service import ChatMinutaError, responder_chat_minuta

    minuta_salva = processo.minuta
    status_inicial = processo.status
    processamento_inicial = processo.status_processamento
    minuta_atual = data.get("minuta_atual", processo.minuta or processo.iaSugestao or "")
    if not isinstance(minuta_atual, str):
        return jsonify({"error": "A minuta atual deve ser um texto."}), 400
    permitir_edicao = (
        data.get("permitir_edicao", True) is True
        and status_inicial != "Concluído"
        and not _minuta_em_processamento(processo)
    )

    try:
        gemini_service = GeminiService()
        knowledge_base_files = _get_chat_knowledge_files(processo)
        knowledge_query = f"Assunto do processo: {processo.assunto}\nPergunta: {pergunta}"
        knowledge_context = _build_chat_knowledge_context(
            gemini_service, knowledge_query, knowledge_base_files,
        )
        resultado, minuta_editada = responder_chat_minuta(
            gemini_service,
            _build_processo_chat_prompt(
                processo, pergunta, conversa,
                knowledge_base_files=knowledge_base_files,
                knowledge_context=knowledge_context,
                minuta_atual=minuta_atual,
            ),
            minuta_atual,
            permitir_edicao,
            model=data.get("model", "gemini-2.5-pro"),
        )
        if minuta_editada is not None:
            if not permitir_edicao:
                return jsonify({"error": "Este processo não permite edição da minuta pelo chat."}), 409
            if "minuta_base" not in data or data["minuta_base"] != minuta_salva:
                return jsonify({"error": "A minuta foi atualizada ou está desatualizada nesta tela. Recarregue o documento antes de pedir a edição novamente."}), 409
            atualizados = ProcessoSEI.query.filter(
                ProcessoSEI.id == processo_id,
                ProcessoSEI.minuta == minuta_salva,
                ProcessoSEI.status == status_inicial,
                ProcessoSEI.status_processamento == processamento_inicial,
            ).update({
                "minuta": minuta_editada,
                "foi_alterado": True,
            }, synchronize_session=False)
            if not atualizados:
                db.session.rollback()
                return jsonify({"error": "O processo mudou durante a edição. Recarregue o documento e tente novamente."}), 409
            db.session.commit()
        resposta = resultado.resposta
    except ChatMinutaError as exc:
        db.session.rollback()
        return jsonify({"error": str(exc)}), 422
    except Exception:
        db.session.rollback()
        logging.exception("Falha no chat do processo %s", processo_id)
        return jsonify({"error": "Não foi possível concluir o pedido do chat. Tente novamente. A minuta não foi alterada por este pedido."}), 502

    return jsonify({
        "resposta": resposta,
        "acao": resultado.acao,
        "minuta_atualizada": minuta_editada is not None,
        "minuta": minuta_editada,
        "conversa": conversa + [
            {"role": "user", "content": pergunta},
            {"role": "assistant", "content": resposta},
        ],
        "knowledge_base_files": knowledge_base_files,
        "processo_id": processo.id,
        "numero": processo.numero,
    }), 200


@processos_bp.route('/<int:processo_id>/status', methods=['PATCH'])
@jwt_required()
@role_required(["analyst", "admin"])
def update_status(processo_id):
    # Atualiza o status e/ou prioridade de um processo
    processo = db.session.get(ProcessoSEI, processo_id)
    if not processo:
        return jsonify({'msg': 'Processo não encontrado'}), 404

    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "Envie um objeto JSON válido."}), 400

    campos_prioridade_legal = (
        "prioridade_oncologica",
        "prioridade_crianca",
        "prioridade_idoso",
    )
    for campo in campos_prioridade_legal:
        if campo in data and not isinstance(data[campo], bool):
            return jsonify({"error": f"'{campo}' deve ser um valor booleano."}), 400
    prioridades_validas = {"Baixa", "Média", "Alta", "Máxima"}
    override = data.get("prioridade_manual_override", processo.prioridade_manual_override)
    justificativa_override = data.get(
        "prioridade_manual_justificativa",
        processo.prioridade_manual_justificativa,
    )
    if (
        "prioridade_manual_override" in data
        and data["prioridade_manual_override"] is None
        and "prioridade_manual_justificativa" not in data
    ):
        justificativa_override = None
    if (
        "prioridade_manual_override" in data
        and override is not None
        and (not isinstance(override, str) or override not in prioridades_validas)
    ):
        return jsonify({"error": "Prioridade manual inválida."}), 400
    if override is not None and (
        not isinstance(justificativa_override, str) or not justificativa_override.strip()
    ):
        return jsonify({"error": "Informe uma justificativa para a prioridade manual."}), 400
    if override is None and justificativa_override:
        return jsonify({"error": "Remova a justificativa ao limpar a prioridade manual."}), 400

    if 'minuta' in data and 'minuta_base' in data:
        if processo.status == "Concluído":
            return jsonify({"error": "Processos concluídos não permitem editar ou desfazer alterações na minuta."}), 409
        if _minuta_em_processamento(processo):
            return jsonify({"error": "Aguarde a conclusão do processamento antes de editar a minuta."}), 409
        if not isinstance(data['minuta'], str):
            return jsonify({"error": "A minuta deve ser um texto."}), 400
        atualizados = ProcessoSEI.query.filter(
            ProcessoSEI.id == processo_id,
            ProcessoSEI.minuta == data['minuta_base'],
            ProcessoSEI.status == processo.status,
            ProcessoSEI.status_processamento == processo.status_processamento,
        ).update({
            "minuta": data['minuta'],
        }, synchronize_session=False)
        if not atualizados:
            db.session.rollback()
            return jsonify({"error": "O processo mudou no servidor. Recarregue a minuta antes de salvar ou desfazer."}), 409
        db.session.refresh(processo)

    if 'status' in data:
        #Quando entrar em 'Em revisão' registra início da análise caso esteja vazio.
        if data['status'] == 'Em revisão' and processo.data_inicio_analise is None:
            processo.data_inicio_analise = datetime.now()
        if data['status'] == 'Concluído' and processo.dataRevisao is None:
            processo.dataRevisao = datetime.now()
        processo.status = data['status']
    if 'remetente' in data:
        processo.remetente = data['remetente']
    if 'prazo_legal_dias' in data:
        processo.prazo_legal_dias = data['prazo_legal_dias']
    if 'data_emissao_documento' in data:
        processo.data_emissao_documento = ProcessoSEI._normalize_datetime(data['data_emissao_documento'])
    if 'data_inicio_analise' in data:
        processo.data_inicio_analise = ProcessoSEI._normalize_datetime(data['data_inicio_analise'])
    if 'prioridade' in data:
        if processo.prioridade_original is None and data['prioridade'] != processo.prioridade:
            processo.prioridade_original = processo.prioridade
        processo.prioridade = data['prioridade']
    if 'foi_alterado' in data:
        processo.foi_alterado = data['foi_alterado']
    if 'prioridade_original' in data:
        processo.prioridade_original = data['prioridade_original']
    for campo in campos_prioridade_legal:
        if campo in data:
            setattr(processo, campo, data[campo])
    if "prioridade_manual_override" in data:
        processo.prioridade_manual_override = override
        processo.prioridade_manual_justificativa = (
            justificativa_override if override is not None else None
        )
    elif "prioridade_manual_justificativa" in data:
        processo.prioridade_manual_justificativa = justificativa_override
    if 'minuta' in data:
        processo.minuta = data['minuta']
    if 'status' in data:
        if data['status'] == 'Concluído' and processo.dataRevisao is None:
            processo.dataRevisao = datetime.now()
        processo.status = data['status']
    if 'complexidade' in data:
        processo.complexidade = data['complexidade']
    if 'complexidade_justificativa' in data:
        processo.complexidade_justificativa = data['complexidade_justificativa']

    if any(campo in data for campo in campos_prioridade_legal) or "prioridade_manual_override" in data:
        processo.atualizar_prioridade()

    db.session.commit()
    return jsonify(processo.to_dict()), 200


# ---------------------------------------------------------------------------
# Dashboard — métricas
# ---------------------------------------------------------------------------

@processos_bp.route('/dashboard/metrics', methods=['GET'])
@jwt_required()
def dashboard_metrics():
    from app.utils.rename_sync_service import obter_info_atualizacao_rename

    counts = db.session.query(
        ProcessoSEI.status,
        func.count(ProcessoSEI.id)
    ).group_by(ProcessoSEI.status).all()

    result = {status: count for status, count in counts}
    rename_info = obter_info_atualizacao_rename()

    analistas_ativos = get_usuarios_elegiveis()
    contagem_por_usuario = db.session.query(
        ProcessoSEI.analista,
        func.count(ProcessoSEI.id).label("total_tasks"),
        func.sum(case((ProcessoSEI.status == "Concluído", 1), else_=0)).label("concluidos"),
        func.sum(case((ProcessoSEI.status != "Concluído", 1), else_=0)).label("pendentes"),
    ).filter(
        ProcessoSEI.analista.isnot(None)
    ).group_by(
        ProcessoSEI.analista
    ).all()

    mapa_usuarios = {
        row.analista: {
            "total_tasks": int(row.total_tasks or 0),
            "pendentes": int(row.pendentes or 0),
            "concluidos": int(row.concluidos or 0),
        }
        for row in contagem_por_usuario
    }

    situacao_usuarios = []
    for u in analistas_ativos:
        stats = mapa_usuarios.get(u.username, {"total_tasks": 0, "pendentes": 0, "concluidos": 0})
        situacao_usuarios.append({
            "id": u.id,
            "username": u.username,
            "email": u.email,
            "total_tasks": stats["total_tasks"],
            "pendentes": stats["pendentes"],
            "concluidos": stats["concluidos"],
        })

    situacao_usuarios.sort(key=lambda item: (-item["total_tasks"], item["username"].lower()))

    return jsonify({
        'preAnalisadosIA': result.get('Pré-análise', 0),
        'emRevisaoHumana': result.get('Em revisão', 0),
        'concluidos': result.get('Concluído', 0),
        'falhas': result.get('Falha na análise', 0) + result.get('Erro de análise', 0),
        'total': sum(result.values()),
        'situacao_usuarios': situacao_usuarios,
        'rename_ultima_atualizacao': rename_info['atualizada_em_texto'],
        'rename_ultima_atualizacao_iso': rename_info['atualizada_em_iso'],
    }), 200


@processos_bp.route('/rename/sincronizar', methods=['POST'])
@jwt_required()
def sincronizar_rename_manual():
    from app.utils.rename_sync_service import sincronizar_rename_diaria
    resultado = sincronizar_rename_diaria()
    status_code = 200 if resultado.get("status") == "ok" else 500
    return jsonify(resultado), status_code

# ---------------------------------------------------------------------------
# Upload e IA (Gemini)
# ---------------------------------------------------------------------------

@processos_bp.route("/upload", methods=["POST"])
@jwt_required()
@role_required(["analyst", "admin"])
def upload_processo():
    if "file" not in request.files:
        return jsonify({"error": "No file part in the request"}), 400
    
    file = request.files["file"]
    if file.filename == "":
        return jsonify({"error": "No selected file"}), 400
    
    numero = request.form.get("numero")
    assunto = request.form.get("assunto")
    prioridade = request.form.get("prioridade")
    remetente = request.form.get("remetente")
    prazo_legal_dias = request.form.get("prazo_legal_dias", type=int)
    data_emissao_doc = request.form.get("data_emissao_documento")

    if not all([numero, assunto, prioridade]):
        return jsonify({"error": "Missing required fields (numero, assunto, prioridade)"}), 400

    # Handle upload to GCS
    try:
        full_path = upload_file_to_gcs(file.stream, file.filename, file.content_type)
    except Exception as e:
        return jsonify({"error": str(e)}), 500

    responsavel_inicial = request.form.get("analista") or selecionar_usuario_menor_carga()

    novo_processo = ProcessoSEI(
        numero=numero,
        assunto=assunto,
        prioridade=prioridade,
        status="Pré-análise",
        status_processamento="Processando",
        arquivoPdf=full_path,
        iaConfidence=0.0,
        remetente=remetente,
        prazo_legal_dias=prazo_legal_dias,
        data_emissao_documento=data_emissao_doc,
        analista=responsavel_inicial,
    )
    
    try:
        db.session.add(novo_processo)
        db.session.commit()
        from flask import current_app
        # Na fila original de upload, enviamos como completo (apenas_minuta = False default)
        analysis_queue.put((current_app._get_current_object(), novo_processo.id))
        print(f"Queued process {novo_processo.id} for background analysis.")
    except IntegrityError:
        db.session.rollback()
        return jsonify({"error": "Já existe um processo com este Número SEI. Por favor, utilize um número diferente."}), 409
    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({"error": f"Failed to save to database: {str(e)}"}), 500

    return jsonify({
        "message": "Upload successful",
        "processo": novo_processo.to_dict()
    }), 201


@processos_bp.route("/<int:processo_id>/analisar", methods=["POST"])
@processos_bp.route("/<int:processo_id>/reprocessar", methods=["POST"])
@jwt_required()
@role_required(["analyst", "admin"])
def analisar_processo(processo_id):
    # 1. Obter o processo do banco de dados
    processo = ProcessoSEI.query.get_or_404(processo_id)
    
    # Extrai a flag (apenas_minuta) do corpo da requisição POST
    data = request.get_json(silent=True) or {}
    apenas_minuta = data.get("apenas_minuta", False)
    
    # 2. Atualizar status de processamento para indicar execução em andamento e limpar erro anterior
    processo.status_processamento = "Processando"
    processo.erro_processamento = None
    if processo.status == "Falha na análise":
        processo.status = "Pré-análise"
    
    try:
        db.session.commit()
        # 3. Enfileirar a tarefa enviando a tupla completa (app, ID, apenas_minuta, retry_count=0)
        analysis_queue.put((current_app._get_current_object(), processo.id, apenas_minuta, 0))
        print(f"{processo.id} enfileirado para análise com Gemini. Apenas Minuta? {apenas_minuta}")
    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({"error": f"Erro ao enfileirar o processo para análise: {str(e)}"}), 500
        
    # 4. Retornar status 202 com o payload informando o status de processamento
    return jsonify({
        "message": "Análise enfileirada com sucesso",
        "processo": processo.to_dict()
    }), 202


@processos_bp.route("/reprocessar-falhas", methods=["POST"])
@jwt_required()
@role_required(["analyst", "admin"])
def reprocessar_falhas():
    falhas = ProcessoSEI.query.filter(
        db.or_(
            ProcessoSEI.status_processamento.in_(["Falhou", "Pendente"]),
            ProcessoSEI.status == "Falha na análise",
            db.and_(
                ProcessoSEI.status == "Pré-análise",
                (ProcessoSEI.minuta.is_(None) | (ProcessoSEI.minuta == "")),
                ProcessoSEI.status_processamento != "Processando"
            )
        )
    ).all()

    if not falhas:
        return jsonify({
            "message": "Nenhum processo com falha ou pendente encontrado para reprocessamento.",
            "count": 0
        }), 200

    app_obj = current_app._get_current_object()
    count = 0
    for processo in falhas:
        processo.status_processamento = "Processando"
        processo.status = "Pré-análise"
        processo.erro_processamento = None
        analysis_queue.put((app_obj, processo.id, False, 0))
        count += 1

    try:
        db.session.commit()
        print(f"Async worker: {count} processo(s) com falha reenfileirados para reprocessamento.")
        return jsonify({
            "message": f"{count} processo(s) reenfileirado(s) para reprocessamento.",
            "count": count
        }), 202
    except Exception as e:
        db.session.rollback()
        traceback.print_exc()
        return jsonify({"error": f"Erro ao enfileirar falhas para reprocessamento: {str(e)}"}), 500


@processos_bp.route("/<int:processo_id>/download", methods=["GET"])
@jwt_required()
@role_required(["analyst", "admin"])
def download_processo(processo_id):
    processo = ProcessoSEI.query.get_or_404(processo_id)
    
    if not processo.arquivoPdf:
        return jsonify({"error": "Nenhum arquivo PDF associado a este processo."}), 400
        
    project_id = os.getenv("GCS_PROJECT_ID")
    bucket_name = os.getenv("GCS_BUCKET_NAME")
    
    if not bucket_name:
        return jsonify({"error": "Configuração GCS_BUCKET_NAME não definida no servidor."}), 500
        
    try:
        client = storage.Client(project=project_id)
        bucket = client.bucket(bucket_name)
        blob = bucket.blob(processo.arquivoPdf)
        
        if not blob.exists():
            return jsonify({"error": "O arquivo PDF não existe no Cloud Storage."}), 404
            
        file_data = blob.download_as_bytes()
        
        # Extrair nome original limpo (removendo prefixo UUID se houver)
        file_basename = os.path.basename(processo.arquivoPdf)
        match = re.match(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}_(.+)$", file_basename, re.IGNORECASE)
        original_filename = match.group(1) if match else file_basename
        
        response = make_response(file_data)
        response.headers.set('Content-Type', 'application/pdf')
        response.headers.set('Content-Disposition', 'attachment', filename=original_filename)
        return response
    except Exception as e:
        traceback.print_exc()
        return jsonify({"error": f"Erro ao baixar arquivo do GCS: {str(e)}"}), 500


@processos_bp.route("/knowledge-base/download", methods=["GET"])
@jwt_required()
@role_required(["analyst", "admin"])
def download_knowledge_base_file():
    raw_file = request.args.get("file", "").strip()
    if not raw_file:
        return jsonify({"error": "Parâmetro 'file' é obrigatório."}), 400
        
    project_id = os.getenv("GCS_PROJECT_ID")
    bucket_name = os.getenv("GCS_BUCKET_NAME")
    knowledge_base_dir = os.getenv("GCS_BUCKET_KNOWLEDGE_BASE", "base_conhecimento")
    
    if not bucket_name:
        return jsonify({"error": "Configuração GCS_BUCKET_NAME não definida no servidor."}), 500

    # Sanitização básica de path
    if ".." in raw_file or raw_file.startswith("/"):
        return jsonify({"error": "Acesso não autorizado ao caminho especificado."}), 403

    file_path = raw_file
    if not file_path.startswith(knowledge_base_dir):
        file_path = f"{knowledge_base_dir}/{file_path}"
        
    try:
        from app.models import KnowledgeDocument
        client = storage.Client(project=project_id)
        bucket = client.bucket(bucket_name)
        blob = bucket.blob(file_path)
        
        # Se não existe exatamente no path fornecido, tenta localizar por nome na base de conhecimento
        if not blob.exists():
            base_query = os.path.basename(raw_file).strip()
            # 1. Busca por nome de arquivo direto ou título exato/parcial
            doc = KnowledgeDocument.query.filter(
                KnowledgeDocument.is_active == True,
                (KnowledgeDocument.filename.ilike(f"%{base_query}%") | KnowledgeDocument.titulo.ilike(f"%{base_query}%"))
            ).first()

            # 2. Se a citação menciona RENAME
            if not doc and "rename" in raw_file.lower():
                doc = KnowledgeDocument.query.filter(
                    KnowledgeDocument.is_active == True,
                    KnowledgeDocument.filename.ilike("%rename%")
                ).first()

            # 3. Busca por correspondência reversa (se algum título/protocolo está contido na citação)
            if not doc:
                all_docs = KnowledgeDocument.query.filter_by(is_active=True).all()
                if "protocolo" in raw_file.lower() or "pcdt" in raw_file.lower():
                    all_docs.sort(key=lambda d: (1 if d.categoria == "Protocolo Clínico" else 0, len(d.titulo or d.filename)), reverse=True)
                else:
                    all_docs.sort(key=lambda d: len(d.titulo or d.filename), reverse=True)

                raw_lower = raw_file.lower()
                for d in all_docs:
                    name = (d.titulo or "").strip().lower()
                    fn = (d.filename or "").replace(".pdf", "").strip().lower()
                    if (len(name) > 3 and name in raw_lower) or (len(fn) > 3 and fn in raw_lower):
                        doc = d
                        break

            if doc and doc.file_path:
                candidate_blob = bucket.blob(doc.file_path)
                if candidate_blob.exists():
                    blob = candidate_blob
                    file_path = doc.file_path

        if not blob.exists():
            if any(k in raw_file.lower() for k in ["processo", "laudo", "prescri", "sei", "receita"]):
                return jsonify({
                    "error": "Esta referência refere-se aos documentos dos autos do próprio processo SEI. Você pode visualizá-los diretamente pelo botão 'Ver PDF' do processo."
                }), 404
            return jsonify({
                "error": f"A referência '{raw_file}' é uma diretriz/citação normativa citada pela IA e não possui um PDF avulso na Base de Conhecimento."
            }), 404
            
        file_data = blob.download_as_bytes()
        original_filename = os.path.basename(file_path)
        
        response = make_response(file_data)
        response.headers.set('Content-Type', 'application/pdf')
        response.headers.set('Content-Disposition', 'attachment', filename=original_filename)
        return response
    except Exception as e:
        traceback.print_exc()
        return jsonify({"error": f"Erro ao baixar arquivo da base de conhecimento: {str(e)}"}), 500


#Verifica processos travados e os tenta processar novamente. Se falhar novamente, marca como 'Erro de análise' para verificação manual.
def limpar_processos():
    try:
        #Define o tempo limite de 2 horas.
        tempo_limite = datetime.now() - timedelta(hours=2)
        
        #Busca processos que estão com a IA engasgada
        processos_erro = ProcessoSEI.query.filter(
            ProcessoSEI.status == "Em análise",
            ProcessoSEI.dataPreAnalise <= tempo_limite # <--- CORRIGIDO AQUI
        ).all()

        if not processos_erro:
            return

        logging.info(f"Faxina: {len(processos_erro)} processos travados encontrados.")

        for processo in processos_erro: #Utilizando o campo "iaSugestao" para saber se já foi tentado reprocessar o processo.
            if processo.iaSugestao == "[RETENTATIVA_IA]":
                #Se o processo falhou novamente.
                processo.status = "Falha na análise"
                processo.erro_processamento = "Falha repetida na IA (Timeout ou travamento). Necessária verificação manual do processo."
                processo.iaSugestao = ""
                processo.dataPreAnalise = datetime.now()
                logging.warning(f"error: Processo {processo.numero} marcado como 'Erro de análise'.")
            
            else:
                #Se o processo falhou apenas uma vez.
                processo.status = "Pré-análise" #Status antes de entrar na IA.
                processo.iaSugestao = "[RETENTATIVA_IA]"
                processo.dataPreAnalise = datetime.now()
                
                #Coloca o processo de volta na fila em memória do Python.
                analysis_queue.put((current_app._get_current_object(), processo.numero))
                
                logging.info(f"Processo {processo.numero} devolvido para a fila de processamento.")

        db.session.commit()

    except Exception as e:
        db.session.rollback()
        logging.error(f"error: {e}")


"""
#Rotina agendada.
Busca processo no SEI, verifica no banco, faz upload pro GCS e joga na fila de análise.
"""
def sincronizar_processos_sei_rotina(app_context): 
    # Verifica se tem algum processo precisando ser reprocessado.
    limpar_processos()

    with app_context.app_context():
        # Chama a função no rpasei para pegar todos os processos da tela inicial.
        try:
            itens_recebidos = rpasei.buscar_todos_processos_recebidos(incluir_atribuicao=True)
        except Exception as e:
            print(f"error: {e}")
            return
        # Loop para passar todos os processos
        for item in itens_recebidos:
            if isinstance(item, dict):
                numero_sei = item.get("numero")
                atribuicao_sei = item.get("atribuicao_sei")
            else:
                numero_sei = item
                atribuicao_sei = None

            if not numero_sei:
                continue

            # Verifica se o processo já existe.
            processo_existente = ProcessoSEI.query.filter_by(numero=numero_sei).first()
            if processo_existente:
                continue 

            # Se não existir, utiliza o RPA para baixar novo documento.
            try:
                # Chama o RPA do SEI.
                resultado_rpa = rpasei.run(numero_sei)
                
                # Erro no RPA.
                if resultado_rpa.get("status") == "erro":
                    print(f"error RPA: {resultado_rpa.get('mensagem')}")
                    continue

                # Documento não encontrado.
                documentos = resultado_rpa.get("documentos", [])
                if not documentos:
                    print(f"error:[{numero_sei}] nenhum documento anexado.")
                    continue

                pdf_unificado = fitz.open()
                
                for doc in documentos:
                    try:
                        # Decodifica o base64 de cada documento retornado pelo RPA
                        doc_bytes = base64.b64decode(doc["base64"])
                        
                        # Abre os bytes como um arquivo PDF temporário
                        temp_pdf = fitz.open(stream=doc_bytes, filetype="pdf")
                        
                        # Insere as páginas deste documento no PDF unificado
                        pdf_unificado.insert_pdf(temp_pdf)
                    except Exception as e:
                        print(f"⚠️ Aviso: Falha ao mesclar o documento {doc.get('nome')}. Erro: {e}")
                        continue
                
                # Extrai o texto completo do PDF unificado para análise de vencimento.
                texto_completo = "\n".join([pagina.get_text() for pagina in pdf_unificado])
                prazo_dias_extraido = rpasei.extrair_data_vencimento(texto_completo)

                # Converte o PDF final (agora com todos os anexos do paciente) para bytes
                pdf_bytes_completos = pdf_unificado.write()
                file_stream = io.BytesIO(pdf_bytes_completos)
                
                # Gera um nome indicando que é o arquivo completo
                nome_base = documentos[0]["nome"] if documentos else "processo_integral.pdf"
                nome_arquivo_gcs = f"sei_import/{uuid.uuid4()}_COMPLETO_{nome_base}"
                
                url_gcs = upload_file_to_gcs(file_stream, nome_arquivo_gcs, content_type="application/pdf")

                # Extrair o remetente trazido pelo RPA
                nome_extraido_do_sei = resultado_rpa.get("nome_remetente") 

                # Verifica se existe um remetente cadastrado para este documento.
                remetente_obj = None
                if nome_extraido_do_sei:
                    remetente_obj = db.session.query(Remetente).filter_by(nome_completo=nome_extraido_do_sei).first()
                
                # Pega a prioridade base do remetente.
                prioridade_remetente = remetente_obj.prioridade if remetente_obj else None

                # Extrair a string do remetente para salvar no banco
                nome_remetente_str = remetente_obj.nome_completo if remetente_obj else nome_extraido_do_sei

                # Seleciona o usuário com menor carga para ser o responsável pelo processo.
                responsavel_designado = resolver_responsavel_por_sei(atribuicao_sei)

                novo_processo = ProcessoSEI(
                    numero=numero_sei,
                    assunto="Importado via Rotina SEI",
                    status="Pré-análise",
                    status_processamento="Processando",
                    arquivoPdf=url_gcs,
                    prazo_legal_dias=prazo_dias_extraido,
                    data_emissao_documento=datetime.now(),
                    remetente=nome_remetente_str,
                    prioridade_original=prioridade_remetente,
                    analista=responsavel_designado,
                )
                
                novo_processo.atualizar_prioridade()

                db.session.add(novo_processo)
                db.session.commit()

                analysis_queue.put((app_context, novo_processo.id))
                
            except Exception as e:
                db.session.rollback() 
                print(f"error: {str(e)}")
                continue
        # Distribui os processos que não tiveram um responsável designado
        distribuir_processos_sem_responsavel()

@processos_bp.route('/relatorios/metrics', methods=['GET'])
@jwt_required()
@role_required(["analyst", "admin"])
def relatorios_metrics():
    trinta_dias_atras = datetime.now() - timedelta(days=30)
    sete_dias_atras = datetime.now() - timedelta(days=7)

    # Total no período (últimos 30 dias)
    total = ProcessoSEI.query.filter(
        ProcessoSEI.dataRecebimento >= trinta_dias_atras
    ).count()

    # Por status
    por_status = db.session.query(
        ProcessoSEI.status,
        func.count(ProcessoSEI.id)
    ).group_by(ProcessoSEI.status).all()

    # Tempo médio de análise
    tempo_medio = db.session.query(
        func.avg(ProcessoSEI.tempo_analise)
    ).filter(
        ProcessoSEI.tempo_analise.isnot(None)
    ).scalar()
    tempo_medio_dias = round((tempo_medio or 0) / 86400, 1)

    # Taxa de aprovação
    total_por_status = sum(c for _, c in por_status)
    concluidos = next((c for s, c in por_status if s == "Concluído"), 0)
    taxa_aprovacao = round((concluidos / total_por_status * 100)) if total_por_status > 0 else 0

    # Recebidos por dia (últimos 7 dias)
    recebidos_por_dia = db.session.query(
        func.date(ProcessoSEI.dataRecebimento).label("dia"),
        func.count(ProcessoSEI.id).label("qtd")
    ).filter(
        ProcessoSEI.dataRecebimento >= sete_dias_atras
    ).group_by(
        func.date(ProcessoSEI.dataRecebimento)
    ).order_by("dia").all()

    # Finalizados por dia (últimos 7 dias)
    finalizados_por_dia = db.session.query(
        func.date(ProcessoSEI.dataRevisao).label("dia"),
        func.count(ProcessoSEI.id).label("qtd")
    ).filter(
        ProcessoSEI.dataRevisao >= sete_dias_atras,
        ProcessoSEI.status == "Concluído"
    ).group_by(
        func.date(ProcessoSEI.dataRevisao)
    ).order_by("dia").all()

    # Tempo médio de espera em Pré-análise (em dias)
    tempo_medio_em_pre_analise = db.session.query(
        func.avg(
            func.extract('epoch', ProcessoSEI.dataRevisao) -
            func.extract('epoch', ProcessoSEI.dataPreAnalise)
        )
    ).filter(
        ProcessoSEI.dataRevisao.isnot(None),
        ProcessoSEI.status == "Concluído"
    ).scalar()
    tempo_medio_em_pre_analise_dias = round((tempo_medio_em_pre_analise or 0) / 86400, 1)

    # Processos com falha na IA
    falhas = ProcessoSEI.query.filter(
        db.or_(
            ProcessoSEI.status_processamento == "Falhou",
            ProcessoSEI.status == "Falha na análise"
        )
    ).count()

    # Processos pendentes
    pendentes = ProcessoSEI.query.filter(
        ProcessoSEI.status.in_(["Em revisão", "Pré-análise"])
    ).count()

    return jsonify({
        "periodo": "Últimos 30 dias",
        "total": total,
        "tempo_medio_dias": tempo_medio_dias,
        "taxa_aprovacao": taxa_aprovacao,
        "por_status": [{"status": s, "qtd": c} for s, c in por_status],
        "metricas_equipe": {
            "recebidos_por_dia": [{"dia": str(r.dia), "qtd": r.qtd} for r in recebidos_por_dia],
            "finalizados_por_dia": [{"dia": str(r.dia), "qtd": r.qtd} for r in finalizados_por_dia],
            "tempo_medio_em_pre_analise_dias": tempo_medio_em_pre_analise_dias,
            "falhas_ia": falhas,
            "pendentes": pendentes,
        }
    }), 200

#Enviar documento direto para o SEI.
@processos_bp.route('/<int:processo_id>/enviar-sei', methods=['POST'])
@jwt_required()
@role_required(["analyst", "admin"])
def enviar_para_sei(processo_id):
    processo = db.session.get(ProcessoSEI, processo_id)
    if not processo:
        return jsonify({'msg': 'Processo não encontrado'}), 404

    data = request.get_json(silent=True) or {}
    minuta_texto = data.get("minuta") or processo.minuta or processo.iaSugestao or ""

    if not minuta_texto.strip():
        return jsonify({"error": "A minuta está vazia e não pode ser enviada ao SEI."}), 400

    try:
        #Chama a função de RPA que acessa o SEI.
        sucesso = rpasei.cria_novo_documento(
            numero_processo=processo.numero,
            minuta=minuta_texto
        )

        if not sucesso:
            return jsonify({"error": "Ocorreu uma falha na automação RPA ao incluir o documento no SEI."}), 500

        #Atualiza o status do processo no banco.
        processo.status = "Concluído"
        processo.minuta = minuta_texto
        if "foi_alterado" in data:
            processo.foi_alterado = data["foi_alterado"]

        db.session.commit()

        return jsonify({
            "message": "Documento criado e salvo com sucesso no SEI",
            "processo": processo.to_dict()
        }), 200

    except Exception as e:
        db.session.rollback()
        logging.error(f"Erro ao enviar documento ao SEI para o processo {processo.id}: {e}")
        return jsonify({"error": f"Erro interno ao interagir com o SEI: {str(e)}"}), 500

@processos_bp.route('/<int:processo_id>/atribuir', methods=['PATCH'])
@jwt_required()
@role_required("admin")
def atribuir_processo(processo_id):
    processo = db.session.get(ProcessoSEI, processo_id)
    if not processo:
        return jsonify({'msg': 'Processo não encontrado'}), 404

    data = request.get_json(silent=True) or {}
    analista_username = (data.get("analista") or "").strip()

    if not analista_username:
        processo.analista = None
        db.session.commit()
        return jsonify({
            "message": "Atribuição removida com sucesso.",
            "processo": processo.to_dict(),
        }), 200

    usuario = User.query.filter_by(username=analista_username, is_active=True).first()
    if not usuario:
        return jsonify({'msg': 'Usuário não encontrado ou inativo'}), 404

    if usuario.has_role("admin") or not usuario.has_role("analyst"):
        return jsonify({'msg': 'Tarefas só podem ser atribuídas a analistas'}), 400

    processo.analista = usuario.username
    db.session.commit()

    return jsonify({
        "message": f"Processo atribuído para {usuario.username}.",
        "processo": processo.to_dict(),
    }), 200


@processos_bp.route('/distribuir-pendentes', methods=['POST'])
@jwt_required()
@role_required("admin")
def distribuir_pendentes_endpoint():
    admins = [
        u.username for u in User.query.join(User.roles).filter(Role.name == "admin").all()
    ]
    if admins:
        ProcessoSEI.query.filter(
            ProcessoSEI.analista.in_(admins),
            ProcessoSEI.status != "Concluído",
        ).update({"analista": None}, synchronize_session=False)
        db.session.commit()

    qtd = distribuir_processos_sem_responsavel()
    return jsonify({
        "message": f"{qtd} processo(s) distribuído(s) entre os analistas com sucesso.",
        "distribuídos": qtd,
    }), 200
