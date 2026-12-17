from flask import Blueprint, request, jsonify
from flask_jwt_extended import jwt_required
from app.models import db, User, Role, bcrypt, ProcessoSEI
from app.utils.decorators import role_required
from flask_jwt_extended import get_jwt_identity

users_bp = Blueprint("users", __name__, url_prefix="/users")

@users_bp.route("/create", methods=["POST"])
@jwt_required()
@role_required("admin")
def create_user():
    data = request.get_json()
    username = data.get("username")
    email = data.get("email")
    password = data.get("password")
    role_name = data.get("role", "analyst")
    sei_username = (data.get("sei_username") or "").strip().lower() or None

    if not username or not email or not password:
        return jsonify({"msg": "Usuário, e-mail e senha são obrigatórios"}), 400

    if User.query.filter_by(username=username).first():
        return jsonify({"msg": "Nome de usuário já existe"}), 409
    if User.query.filter_by(email=email).first():
        return jsonify({"msg": "E-mail já registrado"}), 409
    if sei_username and User.query.filter_by(sei_username=sei_username).first():
        return jsonify({"msg": "Usuário do SEI já está vinculado a outra conta"}), 409

    role = Role.query.filter_by(name=role_name).first()
    if not role:
        return jsonify({"msg": f"Perfil {role_name} não encontrado"}), 400

    new_user = User(
        username=username,
        email=email,
        password=password,
        roles=[role],
        sei_username=sei_username,
    )
    db.session.add(new_user)
    db.session.commit()

    return jsonify({"msg": "Usuário criado com sucesso"}), 201


def delete_user(user_id):
    current_user_id = get_jwt_identity()
    # Usuário que será deletado
    user = User.query.get(user_id)

    if not user:
        return jsonify({
            "msg": "Usuário não encontrado"
        }), 404

    # Impede auto exclusão
    if str(current_user_id) == str(user.id):
        return jsonify({
            "msg": "Você não pode excluir sua própria conta"
        }), 400

    # Verifica se é admin
    if any(role.name == "admin" for role in user.roles):

        total_admins = User.query.join(User.roles).filter(Role.name == "admin").count()

        # Impede apagar o último admin
        if total_admins <= 1:
            return jsonify({
                "msg": "Não é possível excluir o último administrador"
            }), 400

    try:
        db.session.delete(user)
        db.session.commit()

        return jsonify({
            "msg": "Usuário deletado com sucesso"
        }), 200

    except Exception as e:
        db.session.rollback()

        return jsonify({
            "msg": "Erro ao deletar usuário",
            "error": str(e)
        }), 500

@users_bp.route("/<int:user_id>", methods=["DELETE"])
@jwt_required()
@role_required("admin")
def delete_user_endpoint(user_id):
    return delete_user(user_id)


@users_bp.route("/<int:user_id>", methods=["PUT"])
@jwt_required()
@role_required("admin")
def update_user(user_id):
    user = User.query.get(user_id)
    if not user:
        return jsonify({"msg": "Usuário não encontrado"}), 404

    data = request.get_json() or {}
    old_username = user.username
    username = data.get("username")
    email = data.get("email")
    password = data.get("password")
    role_name = data.get("role")

    # Reatribui os processos do usuário antigo para o novo username, caso o username seja alterado (Útil para migrar do cadastro antigo para o novo, linkado ao SEI)
    if username and username.strip():
        new_username = username.strip()
        if new_username != old_username:
            if User.query.filter(User.username == new_username, User.id != user.id).first():
                return jsonify({"msg": "Nome de usuário já existe"}), 409
            user.username = new_username
            # Propaga o novo username para todos os processos já atribuídos a este usuário (No caso de atualização dos dados do usuário pós cadastro inicial)
            ProcessoSEI.query.filter_by(analista=old_username).update(
                {"analista": new_username},
                synchronize_session=False,
            )

    if email and email != user.email:
        if User.query.filter_by(email=email).first():
            return jsonify({"msg": "E-mail já registrado"}), 409
        user.email = email

    if "sei_username" in data:
        sei_username = (data.get("sei_username") or "").strip().lower() or None
        if sei_username:
            existente = User.query.filter(
                User.sei_username == sei_username,
                User.id != user.id
            ).first()
            if existente:
                return jsonify({"msg": "Este usuário do SEI já está vinculado a outra conta"}), 409
        user.sei_username = sei_username

    if password and password.strip():
        user.password = bcrypt.generate_password_hash(password).decode('utf-8')

    if role_name:
        current_roles = [r.name for r in user.roles]
        if "admin" in current_roles and role_name != "admin":
            total_admins = User.query.join(User.roles).filter(Role.name == "admin").count()
            if total_admins <= 1:
                return jsonify({"msg": "Não é possível alterar o perfil do único administrador"}), 400

        role = Role.query.filter_by(name=role_name).first()
        if not role:
            return jsonify({"msg": f"Perfil {role_name} não encontrado"}), 400
        user.roles = [role]

    try:
        db.session.commit()
        return jsonify({"msg": "Usuário atualizado com sucesso"}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({"msg": "Erro ao atualizar usuário", "error": str(e)}), 500


@users_bp.route("/", methods=["GET"])
@jwt_required()
@role_required("admin")
def list_users():
    users = User.query.filter_by(is_active=True).order_by(User.username.asc()).all()
    output = []
    for user in users:
        user_data = {
            "id": user.id,
            "username": user.username,
            "email": user.email,
            "sei_username": user.sei_username,
            "is_active": user.is_active,
            "roles": [role.name for role in user.roles]
        }
        output.append(user_data)
    return jsonify({"users": output}), 200

