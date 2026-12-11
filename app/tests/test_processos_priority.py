import json


def get_auth_token(client):
    client.post(
        "/auth/register",
        json={
            "username": "priority_test",
            "email": "priority_test@example.com",
            "password": "password123",
            "role": "admin",
        },
    )
    login = client.post(
        "/auth/login",
        json={"email": "priority_test@example.com", "password": "password123"},
    )
    return login.get_json()["access_token"]


def test_legal_priority_flags_force_maximum_and_can_be_cleared(client):
    from app.models import ProcessoSEI, db

    token = get_auth_token(client)
    headers = {"Authorization": f"Bearer {token}"}

    with client.application.app_context():
        processo = ProcessoSEI(
            numero="SEI-PRIORIDADE-1",
            assunto="Solicitação de tratamento",
            status="Pré-análise",
            prioridade="Média",
            prioridade_original="Alta",
            remetente="Unidade de teste",
        )
        db.session.add(processo)
        db.session.commit()
        processo_id = processo.id

    for campo in (
        "prioridade_oncologica",
        "prioridade_crianca",
        "prioridade_idoso",
    ):
        response = client.patch(
            f"/processos/{processo_id}/status",
            json={campo: True},
            headers=headers,
        )

        assert response.status_code == 200
        assert response.get_json()["prioridade"] == "Máxima"
        assert response.get_json()[campo] is True

        with client.application.app_context():
            processo_salvo = db.session.get(ProcessoSEI, processo_id)
            assert processo_salvo.prioridade == "Máxima"

        response = client.patch(
            f"/processos/{processo_id}/status",
            json={campo: False},
            headers=headers,
        )

        assert response.status_code == 200
        assert response.get_json()["prioridade"] == "Alta"
        assert response.get_json()[campo] is False


def test_legal_priority_flags_require_boolean_values(client):
    from app.models import ProcessoSEI, db

    token = get_auth_token(client)
    headers = {"Authorization": f"Bearer {token}"}

    with client.application.app_context():
        processo = ProcessoSEI(
            numero="SEI-PRIORIDADE-2",
            assunto="Solicitação de tratamento",
            status="Pré-análise",
            prioridade="Média",
        )
        db.session.add(processo)
        db.session.commit()
        processo_id = processo.id

    response = client.patch(
        f"/processos/{processo_id}/status",
        json={"prioridade_crianca": "true"},
        headers=headers,
    )

    assert response.status_code == 400
    assert "prioridade_crianca" in response.get_json()["error"]


def test_automatic_priority_uses_detected_age_and_oncology_and_allows_justified_override(client):
    from app.models import ProcessoSEI, db

    token = get_auth_token(client)
    headers = {"Authorization": f"Bearer {token}"}

    with client.application.app_context():
        processo = ProcessoSEI(
            numero="SEI-PRIORIDADE-3",
            assunto="Solicitação de tratamento",
            status="Pré-análise",
            prioridade="Baixa",
            resumo=json.dumps(
                {
                    "resumo_processo": {
                        "idade_paciente": 11,
                        "cid_informado": "C50.9",
                        "diagnostico_informado": "Neoplasia maligna de mama",
                    }
                }
            ),
        )
        db.session.add(processo)
        db.session.commit()
        processo_id = processo.id

    response = client.get(
        f"/processos/{processo_id}",
        headers=headers,
    )

    assert response.status_code == 200
    process_data = response.get_json()
    assert process_data["prioridade"] == "Máxima"
    assert [item["codigo"] for item in process_data["prioridade_automatica_motivos"]] == [
        "tratamento_oncologico",
        "crianca",
    ]

    response = client.patch(
        f"/processos/{processo_id}/status",
        json={"prioridade_manual_override": "Alta"},
        headers=headers,
    )
    assert response.status_code == 400
    assert "justificativa" in response.get_json()["error"]

    response = client.patch(
        f"/processos/{processo_id}/status",
        json={
            "prioridade_manual_override": "Alta",
            "prioridade_manual_justificativa": "Revisão humana do enquadramento.",
        },
        headers=headers,
    )

    assert response.status_code == 200
    assert response.get_json()["prioridade"] == "Alta"
    assert response.get_json()["prioridade_manual_justificativa"] == "Revisão humana do enquadramento."

    response = client.patch(
        f"/processos/{processo_id}/status",
        json={"prioridade_manual_override": None},
        headers=headers,
    )

    assert response.status_code == 200
    assert response.get_json()["prioridade"] == "Máxima"
    assert response.get_json()["prioridade_manual_justificativa"] is None


def test_automatic_age_priority_uses_requested_age_cutoffs():
    from app.models import ProcessoSEI

    for age, expected_code in (
        (None, None),
        (11, "crianca"),
        (12, None),
        (59, None),
        (60, "pessoa_idosa"),
    ):
        processo = ProcessoSEI(
            numero=f"SEI-IDADE-{age}",
            assunto="Solicitação",
            status="Pré-análise",
            resumo=json.dumps({"resumo_processo": {"idade_paciente": age}}),
        )
        reasons = {item["codigo"] for item in processo.prioridades_automaticas()}
        assert reasons == ({expected_code} if expected_code else set())


def test_birth_date_and_explicit_child_description_trigger_priority_without_saving_birth_date():
    from datetime import date

    from app.models import ProcessoSEI, normalizar_dados_etarios

    for resumo_processo, expected_code in (
        ({"data_nascimento_paciente": "2016-12-11"}, "crianca"),
        ({"paciente_crianca": True}, "crianca"),
        ({"paciente_idoso": True}, "pessoa_idosa"),
    ):
        normalizar_dados_etarios(resumo_processo, data_referencia=date(2026, 12, 11))
        processo = ProcessoSEI(
            numero="SEI-IDADE-AUTOMATICA",
            assunto="Solicitação",
            status="Pré-análise",
            resumo=json.dumps({"resumo_processo": resumo_processo}),
        )

        assert any(
            item["codigo"] == expected_code
            for item in processo.prioridades_automaticas()
        )
        assert "data_nascimento_paciente" not in resumo_processo
