import json
import re
import unicodedata
from datetime import datetime, timezone, date
from flask_sqlalchemy import SQLAlchemy
from flask_bcrypt import Bcrypt

db = SQLAlchemy()
bcrypt = Bcrypt()


def _resumo_processo_dict(resumo):
    if isinstance(resumo, str):
        try:
            resumo = json.loads(resumo)
        except json.JSONDecodeError:
            return {}
    if not isinstance(resumo, dict):
        return {}
    resumo_processo = resumo.get("resumo_processo")
    return resumo_processo if isinstance(resumo_processo, dict) else {}


def _idade_paciente(resumo_processo):
    idade = resumo_processo.get("idade_paciente")
    if isinstance(idade, int) and not isinstance(idade, bool):
        return idade if 0 <= idade <= 130 else None
    if isinstance(idade, str):
        match = re.fullmatch(r"\s*(\d{1,3})(?:\s+anos?)?\s*", idade, re.IGNORECASE)
        if match:
            idade = int(match.group(1))
            return idade if idade <= 130 else None
    return None


def normalizar_dados_etarios(resumo_processo, data_referencia=None):
    idade = _idade_paciente(resumo_processo)
    if idade is None:
        nascimento = resumo_processo.get("data_nascimento_paciente")
        if isinstance(nascimento, datetime):
            nascimento = nascimento.date()
        if isinstance(nascimento, date):
            data_nascimento = nascimento
        elif isinstance(nascimento, str):
            data_nascimento = None
            for formato in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y"):
                try:
                    data_nascimento = datetime.strptime(nascimento.strip(), formato).date()
                    break
                except ValueError:
                    continue
        else:
            data_nascimento = None

        referencia = data_referencia or date.today()
        if data_nascimento and data_nascimento <= referencia:
            idade = referencia.year - data_nascimento.year
            if (referencia.month, referencia.day) < (data_nascimento.month, data_nascimento.day):
                idade -= 1
            if not 0 <= idade <= 130:
                idade = None

    resumo_processo["idade_paciente"] = idade
    for campo in ("paciente_crianca", "paciente_idoso"):
        if not isinstance(resumo_processo.get(campo), bool):
            resumo_processo[campo] = None
    resumo_processo.pop("data_nascimento_paciente", None)
    return idade


def _is_treatment_oncologic(resumo_processo):
    cids = resumo_processo.get("cid_informado", "")
    if isinstance(cids, list):
        cids = " ".join(
            str(item.get("codigo", "")) if isinstance(item, dict) else str(item)
            for item in cids
        )
    if re.search(
        r"(?<![A-Z0-9])C(?:0[0-9]|[1-8][0-9]|9[0-7])(?:\.\d{1,2})?(?!\d)",
        str(cids),
        re.IGNORECASE,
    ):
        return True

    clinical_text = " ".join(
        str(resumo_processo.get(field, ""))
        for field in ("diagnostico_informado", "objetivo_da_solicitacao")
    )
    normalized_text = "".join(
        character
        for character in unicodedata.normalize("NFKD", clinical_text).casefold()
        if not unicodedata.combining(character)
    )
    return bool(
        re.search(
            r"\b(?:oncolog\w*|cancer\w*|neoplasia maligna|tumor maligno|carcinoma|"
            r"leucemia|linfoma|mieloma|sarcoma|melanoma)\b",
            normalized_text,
        )
    )


def _is_child(resumo_processo):
    age = _idade_paciente(resumo_processo)
    if age is not None:
        return age < 12
    return resumo_processo.get("paciente_crianca") is True


def _is_older_adult(resumo_processo):
    age = _idade_paciente(resumo_processo)
    if age is not None:
        return age >= 60
    return resumo_processo.get("paciente_idoso") is True


AUTO_MAX_PRIORITY_RULES = (
    ("tratamento_oncologico", "Tratamento oncológico", _is_treatment_oncologic),
    ("crianca", "Criança até 11 anos", _is_child),
    ("pessoa_idosa", "Pessoa idosa a partir de 60 anos", _is_older_adult),
)


user_roles = db.Table(
    'user_roles',
    db.Column('user_id', db.Integer, db.ForeignKey('users.id'), primary_key=True),
    db.Column('role_id', db.Integer, db.ForeignKey('roles.id'), primary_key=True)
)

class User(db.Model):
    __tablename__ = 'users'
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    sei_username = db.Column(db.String(80), unique=True, nullable=True)
    password = db.Column(db.String(128), nullable=False)
    is_active = db.Column(db.Boolean, default=True)

    roles = db.relationship('Role', secondary=user_roles, lazy='subquery',
                            backref=db.backref('users', lazy=True))

    def __init__(self, username, email, password, roles=None, sei_username=None):
        self.username = username
        self.email = email
        self.sei_username = (sei_username or "").strip().lower() or None
        self.password = bcrypt.generate_password_hash(password).decode('utf-8')
        if roles is not None:
            self.roles = roles

    def check_password(self, password):
        return bcrypt.check_password_hash(self.password, password)

    def has_role(self, role_name):
        return any(role.name == role_name for role in self.roles)

    def __repr__(self):
        return f'<User {self.username}>'

class Role(db.Model):
    __tablename__ = 'roles'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), unique=True, nullable=False)

    def __init__(self, name):
        self.name = name

    def __repr__(self):
        return f'<Role {self.name}>'


def utcnow():
    return datetime.now(timezone.utc)

class ResumoBatchRun(db.Model):
    __tablename__ = 'resumo_batch_runs'

    id = db.Column(db.Integer, primary_key=True)
    status = db.Column(db.String(30), nullable=False, default="running")
    trigger_type = db.Column(db.String(30), nullable=False, default="manual")
    triggered_by = db.Column(db.String(120), nullable=False, default="sistema")
    started_at = db.Column(db.DateTime(timezone=True), default=utcnow, nullable=False)
    finished_at = db.Column(db.DateTime(timezone=True), nullable=True)
    duration_seconds = db.Column(db.Integer, nullable=False, default=0)
    total_seis = db.Column(db.Integer, nullable=False, default=0)
    generated_count = db.Column(db.Integer, nullable=False, default=0)
    failed_count = db.Column(db.Integer, nullable=False, default=0)
    sei_ids_json = db.Column(db.Text, nullable=False, default="[]")
    logs_json = db.Column(db.Text, nullable=False, default="[]")
    error_message = db.Column(db.Text, nullable=True)

    versions = db.relationship('ResumoTecnicoVersion', backref='batch_run', lazy=True)

    @property
    def sei_ids(self):
        return json.loads(self.sei_ids_json or "[]")

    @sei_ids.setter
    def sei_ids(self, value):
        self.sei_ids_json = json.dumps(value or [], ensure_ascii=False)

    @property
    def logs(self):
        return json.loads(self.logs_json or "[]")

    @logs.setter
    def logs(self, value):
        self.logs_json = json.dumps(value or [], ensure_ascii=False)

    def append_log(self, level: str, message: str):
        entries = self.logs
        entries.append({"timestamp": utcnow().isoformat(), "level": level, "message": message})
        self.logs = entries

    def finish(self, status="success", error_message=None):
        self.status = status
        self.finished_at = utcnow()
        self.error_message = error_message
        if self.started_at and self.finished_at:
            started_at = self.started_at
            finished_at = self.finished_at
            if started_at.tzinfo is None:
                started_at = started_at.replace(tzinfo=timezone.utc)
            if finished_at.tzinfo is None:
                finished_at = finished_at.replace(tzinfo=timezone.utc)
            self.duration_seconds = max(0, int((finished_at - started_at).total_seconds()))

    def to_dict(self):
        return {
            "id": self.id,
            "status": self.status,
            "trigger_type": self.trigger_type,
            "triggered_by": self.triggered_by,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "duration_seconds": self.duration_seconds,
            "total_seis": self.total_seis,
            "generated_count": self.generated_count,
            "failed_count": self.failed_count,
            "sei_ids": self.sei_ids,
            "error_message": self.error_message,
            "logs": self.logs,
        }

class ResumoTecnicoVersion(db.Model):
    __tablename__ = 'resumo_tecnico_versions'

    id = db.Column(db.Integer, primary_key=True)
    sei_id = db.Column(db.String(40), nullable=False, index=True)
    version = db.Column(db.Integer, nullable=False)
    payload_json = db.Column(db.Text, nullable=False)
    minuta = db.Column(db.Text, nullable=False, default="")
    generated_at = db.Column(db.DateTime(timezone=True), default=utcnow, nullable=False)
    generated_by = db.Column(db.String(120), nullable=False, default="sistema")
    source = db.Column(db.String(30), nullable=False, default="manual")
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    batch_run_id = db.Column(db.Integer, db.ForeignKey('resumo_batch_runs.id'), nullable=True)

    @property
    def payload(self):
        return json.loads(self.payload_json or "{}")

    @payload.setter
    def payload(self, value):
        self.payload_json = json.dumps(value or {}, ensure_ascii=False)

    @classmethod
    def create_new(cls, sei_id, payload, minuta, generated_by="sistema", source="manual", batch_run_id=None):
        latest = cls.query.filter_by(sei_id=sei_id).order_by(cls.version.desc()).first()
        cls.query.filter_by(sei_id=sei_id, is_active=True).update({"is_active": False})
        item = cls(
            sei_id=str(sei_id),
            version=(latest.version if latest else 0) + 1,
            minuta=minuta or "",
            generated_by=generated_by or "sistema",
            source=source,
            is_active=True,
            batch_run_id=batch_run_id,
        )
        item.payload = payload
        db.session.add(item)
        db.session.flush()
        return item

    def to_dict(self):
        return {
            "id": self.id,
            "sei_id": self.sei_id,
            "version": self.version,
            "resumoTecnico": self.payload,
            "minuta": self.minuta,
            "generated_at": self.generated_at.isoformat() if self.generated_at else None,
            "generated_by": self.generated_by,
            "source": self.source,
            "is_active": self.is_active,
            "batch_run_id": self.batch_run_id,
        }

class ResumoReexecutionRequest(db.Model):
    __tablename__ = 'resumo_reexecution_requests'

    id = db.Column(db.Integer, primary_key=True)
    sei_id = db.Column(db.String(40), nullable=False, index=True)
    requested_at = db.Column(db.DateTime(timezone=True), default=utcnow, nullable=False)
    requested_by = db.Column(db.String(120), nullable=False, default="sistema")
    status = db.Column(db.String(30), nullable=False, default="pending")
    fulfilled_at = db.Column(db.DateTime(timezone=True), nullable=True)

    def to_dict(self):
        return {
            "id": self.id,
            "sei_id": self.sei_id,
            "requested_at": self.requested_at.isoformat() if self.requested_at else None,
            "requested_by": self.requested_by,
            "status": self.status,
            "fulfilled_at": self.fulfilled_at.isoformat() if self.fulfilled_at else None,
        }

class ResumoBatchSchedule(db.Model):
    __tablename__ = 'resumo_batch_schedules'

    id = db.Column(db.Integer, primary_key=True)
    enabled = db.Column(db.Boolean, nullable=False, default=False)
    time = db.Column(db.String(5), nullable=False, default="03:00")
    updated_at = db.Column(db.DateTime(timezone=True), default=utcnow, nullable=False)
    updated_by = db.Column(db.String(120), nullable=False, default="sistema")
    last_run_date = db.Column(db.String(10), nullable=True)

    @classmethod
    def singleton(cls):
        schedule = cls.query.first()
        if not schedule:
            schedule = cls()
            db.session.add(schedule)
            db.session.flush()
        return schedule

    def to_dict(self):
        return {
            "id": self.id,
            "enabled": self.enabled,
            "time": self.time,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
            "updated_by": self.updated_by,
            "last_run_date": self.last_run_date,
        }

class ProcessoSEI(db.Model):
    __tablename__ = 'processos_sei'

    id = db.Column(db.Integer, primary_key=True)
    numero = db.Column(db.String(50), unique=True, nullable=False)
    assunto = db.Column(db.Text, nullable=False)
    partes = db.Column(db.Text, nullable=True)
    resumo = db.Column(db.Text, nullable=True)
    status = db.Column(db.String(50), nullable=False)
    status_processamento = db.Column(db.String(50), nullable=False, default="Concluído")
    erro_processamento = db.Column(db.Text, nullable=True)
    tempo_analise = db.Column(db.Integer, nullable=True)
    dataRecebimento = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    prioridade = db.Column(db.String(50), nullable=False)
    prioridade_original = db.Column(db.String(50), nullable=True)
    prioridade_oncologica = db.Column(db.Boolean, nullable=False, default=False)
    prioridade_crianca = db.Column(db.Boolean, nullable=False, default=False)
    prioridade_idoso = db.Column(db.Boolean, nullable=False, default=False)
    prioridade_manual_override = db.Column(db.String(20), nullable=True)
    prioridade_manual_justificativa = db.Column(db.Text, nullable=True)
    foi_alterado = db.Column(db.Boolean, nullable=False, default=False)
    arquivoPdf = db.Column(db.String(255), nullable=True)
    iaConfidence = db.Column(db.Float, nullable=False, default=0.0)
    analista = db.Column(db.String(100), nullable=True)
    dataRevisao = db.Column(db.DateTime, nullable=True)
    dataPreAnalise = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    iaSugestao = db.Column(db.Text, nullable=True)
    minuta = db.Column(db.Text, nullable=True)
    jurisprudenciasSugeridas = db.Column(db.JSON, nullable=False, default=list)
    data_emissao_documento = db.Column(db.DateTime, nullable=True)
    prazo_legal_dias = db.Column(db.Integer, nullable=True)
    data_inicio_analise = db.Column(db.DateTime, nullable=True)
    remetente = db.Column(db.String(150), nullable=True)
    complexidade = db.Column(db.String(50), nullable=True)
    complexidade_justificativa = db.Column(db.Text, nullable=True)
    alerta_ocr = db.Column(db.Boolean, default=False)

    @staticmethod
    def _normalize_datetime(value):
        if value is None:
            return None
        if isinstance(value, datetime):
            return value
        if isinstance(value, date):
            return datetime.combine(value, datetime.min.time())
        if isinstance(value, str):
            formats = [
                "%Y-%m-%dT%H:%M:%S",
                "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%d",
                "%d/%m/%Y %H:%M:%S",
                "%d/%m/%Y"
            ]
            for fmt in formats:
                try:
                    return datetime.strptime(value, fmt)
                except ValueError:
                    continue
            raise ValueError(
                "Invalid datetime string format for ProcessoSEI field: %r" % value
            )
        raise TypeError(
            "Invalid type for datetime field, expected datetime/date/str, got %s" % type(value)
        )


#Sistema da paginação.
    @property
    def data_vencimento(self): #Calcula data limite.
        try:
            if self.data_emissao_documento and self.prazo_legal_dias:
                from datetime import timedelta
                # Garante que o prazo seja tratado como número inteiro para evitar TypeError
                prazo = int(self.prazo_legal_dias) 
                return self.data_emissao_documento + timedelta(days=prazo)
        except Exception:
            pass
        return None

    @property
    def dias_restantes(self): #Quantidade de dias até o vencimento.
        try:
            if self.data_vencimento:
                from datetime import datetime
                return (self.data_vencimento.date() - datetime.now().date()).days
        except Exception:
            pass
        return None


    #Calcula a prioridade baseada no prazo restante.
    def calcular_prioridade_prazo(self, data_vencimento):
        if not data_vencimento: #Não tem prazo definido.
            return "Baixa" #Prioridade baixa
            
        hoje = date.today()
        
        if isinstance(data_vencimento, datetime):
            data_vencimento = data_vencimento.date()
            
        dias_restantes = (data_vencimento - hoje).days

        if dias_restantes <= 0: #Prazo no dia do vencimento ou já vencido.
            return "Máxima" 
        elif dias_restantes <= 3: #3 dias para o fim do prazo.
            return "Alta" 
        elif dias_restantes <= 7: #Uma semana para o fim do prazo.
            return "Média" 
        else: #Mais de uma semana para o fim do prazo.
            return "Baixa" 

    def prioridades_automaticas(self):
        resumo_processo = _resumo_processo_dict(self.resumo)
        return [
            {"codigo": codigo, "descricao": descricao}
            for codigo, descricao, regra in AUTO_MAX_PRIORITY_RULES
            if regra(resumo_processo)
        ]

    #Atualiza a prioridade do processo cruzando o prazo com a prioridade do remetente.
    def atualizar_prioridade(self):
        if self.prioridade_manual_override is not None:
            self.prioridade = self.prioridade_manual_override
            return self.prioridade

        prioridade_manual = any(
            (
                self.prioridade_oncologica,
                self.prioridade_crianca,
                self.prioridade_idoso,
            )
        )
        if self.prioridades_automaticas() or prioridade_manual:
            self.prioridade = "Máxima"
            return self.prioridade

        #Calcula a prioridade baseada exclusivamente na data de vencimento
        prioridade_prazo = self.calcular_prioridade_prazo(self.data_vencimento)
        
        #Se não existir remetente, assume apenas a prioridade ditada pelo prazo.
        if not self.remetente or not self.prioridade_original:
            self.prioridade = prioridade_prazo
            return self.prioridade
            
        pesos = {"Baixa": 1, "Média": 2, "Alta": 3, "Máxima": 4}
        
        peso_original = pesos.get(self.prioridade_original, 1)
        peso_prazo = pesos.get(prioridade_prazo, 1)
        
        #A prioridade final será sempre a mais urgente entre o remetente e o prazo.
        if peso_prazo > peso_original:
            self.prioridade = prioridade_prazo
        else:
            self.prioridade = self.prioridade_original
            
        return self.prioridade

    def __init__(
        self,
        numero,
        assunto,
        status,
        prioridade="Baixa", 
        analista=None,
        iaSugestao=None,
        minuta=None,
        jurisprudenciasSugeridas=None,
        resumo=None,
        partes=None,
        iaConfidence=None,
        dataRecebimento=None,
        dataPreAnalise=None,
        dataRevisao=None,
        arquivoPdf=None,
        prioridade_original=None,
        prioridade_oncologica=False,
        prioridade_crianca=False,
        prioridade_idoso=False,
        prioridade_manual_override=None,
        prioridade_manual_justificativa=None,
        foi_alterado=False,
        status_processamento="Concluído",
        erro_processamento=None,
        tempo_analise=None,
        data_emissao_documento=None,
        prazo_legal_dias=None,
        data_inicio_analise=None,
        remetente=None,
    ):
        self.numero = numero
        self.assunto = assunto
        self.status = status
        self.prioridade = prioridade
        self.status_processamento = status_processamento
        self.tempo_analise = tempo_analise
        self.analista = analista
        self.iaSugestao = iaSugestao
        self.minuta = minuta
        self.jurisprudenciasSugeridas = jurisprudenciasSugeridas if jurisprudenciasSugeridas is not None else []
        self.resumo = resumo
        self.partes = partes
        self.arquivoPdf = arquivoPdf
        self.prioridade_original = prioridade_original
        self.prioridade_oncologica = prioridade_oncologica
        self.prioridade_crianca = prioridade_crianca
        self.prioridade_idoso = prioridade_idoso
        self.prioridade_manual_override = prioridade_manual_override
        self.prioridade_manual_justificativa = prioridade_manual_justificativa
        self.foi_alterado = foi_alterado
        self.erro_processamento = erro_processamento
        self.prazo_legal_dias = prazo_legal_dias
        self.remetente = remetente

        if iaConfidence is not None:
            self.iaConfidence = iaConfidence
        if dataRecebimento is not None:
            self.dataRecebimento = self._normalize_datetime(dataRecebimento)
        if dataPreAnalise is not None:
            self.dataPreAnalise = self._normalize_datetime(dataPreAnalise)
        if dataRevisao is not None:
            self.dataRevisao = self._normalize_datetime(dataRevisao)
        if data_emissao_documento is not None:
            self.data_emissao_documento = self._normalize_datetime(data_emissao_documento)
        if data_inicio_analise is not None:
            self.data_inicio_analise = self._normalize_datetime(data_inicio_analise)

    def to_dict(self):
        #Recalcula as prioridades sempre que a página é aberta no front.
        self.atualizar_prioridade()
        
        return {
            'id': str(self.id),
            'numero': self.numero,
            'assunto': self.assunto,
            'partes': self.partes,
            'resumo': self.resumo,
            'status': self.status,
            'status_processamento': self.status_processamento,
            'erro_processamento': self.erro_processamento,
            'tempo_analise': self.tempo_analise,
            'prioridade': self.prioridade,
            'prioridade_oncologica': self.prioridade_oncologica,
            'prioridade_crianca': self.prioridade_crianca,
            'prioridade_idoso': self.prioridade_idoso,
            'prioridade_automatica_motivos': self.prioridades_automaticas(),
            'prioridade_manual_override': self.prioridade_manual_override,
            'prioridade_manual_justificativa': self.prioridade_manual_justificativa,
            'dataRecebimento': self.dataRecebimento.strftime('%d/%m/%Y') if self.dataRecebimento else None,
            'dataPreAnalise': self.dataPreAnalise.strftime('%d/%m/%Y') if self.dataPreAnalise else None,
            'dataRevisao': self.dataRevisao.strftime('%d/%m/%Y') if self.dataRevisao else None,
            'data_emissao_documento': self.data_emissao_documento.strftime('%d/%m/%Y') if self.data_emissao_documento else None,
            'data_inicio_analise': self.data_inicio_analise.strftime('%d/%m/%Y %H:%M') if self.data_inicio_analise else None,
            'prazo_legal_dias': self.prazo_legal_dias,
            'remetente': self.remetente or "Não Informado",
            'iaConfidence': self.iaConfidence,
            'iaSugestao': self.iaSugestao or '',
            'minuta': self.minuta,
            'jurisprudenciasSugeridas': self.jurisprudenciasSugeridas or [],
            'analista': self.analista,
            'isEditadoLocalmente': self.foi_alterado or (
                self.prioridade_original is not None and self.prioridade_original != self.prioridade
            ),
            'arquivoPdf': self.arquivoPdf,
            'data_vencimento': self.data_vencimento.strftime('%d/%m/%Y') if self.data_vencimento else None,
            'dias_restantes': self.dias_restantes,
            'complexidade': self.complexidade,
            'complexidade_justificativa': self.complexidade_justificativa,
            'alerta_ocr': self.alerta_ocr or False,
        }

    def __repr__(self):
        return f'<ProcessoSEI {self.numero}>'

class PromptConfig(db.Model):
    __tablename__ = 'prompt_configs'

    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(50), unique=True, nullable=False, default="resumo_default")
    system_prompt = db.Column(db.Text, nullable=False)
    updated_at = db.Column(db.DateTime(timezone=True), default=utcnow, nullable=False)
    updated_by = db.Column(db.String(120), nullable=False, default="sistema")

    @classmethod
    def get_or_create_default(cls, default_prompt_text: str, key: str = "resumo_default"):
        item = cls.query.filter_by(key=key).first()
        if not item:
            item = cls(key=key, system_prompt=default_prompt_text)
            db.session.add(item)
            db.session.commit()
        return item

    def to_dict(self):
        return {
            "id": self.id,
            "key": self.key,
            "system_prompt": self.system_prompt,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
            "updated_by": self.updated_by,
        }

class Remetente(db.Model):
    __tablename__ = 'remetentes'

    id = db.Column(db.Integer, primary_key=True)
    prefixo = db.Column(db.String(50), nullable=True)
    nome_completo = db.Column(db.String(255), nullable=False)
    sigla = db.Column(db.String(50), nullable=False)
    cor = db.Column(db.String(20), nullable=True, default="#000000")
    prioridade = db.Column(db.String(20), nullable=False, default="Baixa")

    def to_dict(self):
        return {
            "id": self.id,
            "prefixo": self.prefixo,
            "nome_completo": self.nome_completo,
            "sigla": self.sigla,
            "cor": self.cor,
            "prioridade": self.prioridade
        }

    def __repr__(self):
        return f'<Remetente {self.sigla}: {self.nome_completo}>'


class TextoCategoria(db.Model):
    __tablename__ = 'categorias_textos_padroes'

    id = db.Column(db.Integer, primary_key=True)
    nome = db.Column(db.String(255), nullable=False)
    textos = db.relationship('TextoPadrao', back_populates='categoria')

    def to_dict(self):
        return {
            "id": self.id,
            "nome": self.nome,
        }


class TextoPadrao(db.Model):
    __tablename__ = 'textos_padroes'

    id = db.Column(db.Integer, primary_key=True)
    titulo = db.Column(db.String(255), nullable=False)
    conteudo = db.Column(db.Text, nullable=False)
    categoria_id = db.Column(
        db.Integer,
        db.ForeignKey('categorias_textos_padroes.id', ondelete='SET NULL'),
        nullable=True,
    )
    categoria = db.relationship('TextoCategoria', back_populates='textos')

    def to_dict(self):
        return {
            "id": self.id,
            "titulo": self.titulo,
            "conteudo": self.conteudo,
            "categoriaId": self.categoria_id or 0,
        }


class KnowledgeDocument(db.Model):
    __tablename__ = 'knowledge_documents'

    id = db.Column(db.Integer, primary_key=True)
    titulo = db.Column(db.String(255), nullable=False)
    descricao = db.Column(db.Text, nullable=True)
    categoria = db.Column(db.String(100), nullable=False, default="Protocolo Clínico")
    filename = db.Column(db.String(255), nullable=False)
    file_path = db.Column(db.String(500), nullable=False)
    file_size = db.Column(db.Integer, nullable=True)
    mime_type = db.Column(db.String(100), nullable=True, default="application/pdf")
    created_at = db.Column(db.DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at = db.Column(db.DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)
    created_by = db.Column(db.String(120), nullable=False, default="sistema")
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    def __init__(
        self,
        titulo,
        filename,
        file_path,
        categoria="Protocolo Clínico",
        descricao=None,
        file_size=None,
        mime_type="application/pdf",
        created_by="sistema"
    ):
        self.titulo = titulo
        self.filename = filename
        self.file_path = file_path
        self.categoria = categoria
        self.descricao = descricao
        self.file_size = file_size
        self.mime_type = mime_type
        self.created_by = created_by

    def to_dict(self):
        return {
            "id": self.id,
            "titulo": self.titulo,
            "descricao": self.descricao or "",
            "categoria": self.categoria,
            "filename": self.filename,
            "file_path": self.file_path,
            "file_size": self.file_size,
            "mime_type": self.mime_type,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
            "created_by": self.created_by,
            "is_active": self.is_active,
        }

    def __repr__(self):
        return f'<KnowledgeDocument {self.titulo} ({self.categoria})>'