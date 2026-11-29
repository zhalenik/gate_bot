"""Cookie-independent enrolment and logout for the native GateBot client."""
from flask import Blueprint, jsonify, request
from identity_service import OtpRateLimit
import legal_documents as legal


def create_blueprint(provider):
    bp=Blueprint('native_auth',__name__,url_prefix='/api/native/v1/auth')

    def body():
        request.max_content_length=4096
        data=request.get_json(silent=True)
        if not isinstance(data,dict):
            raise ValueError('Ожидается объект JSON')
        return data

    @bp.errorhandler(ValueError)
    def invalid(error):
        if isinstance(error,OtpRateLimit):
            return jsonify(message=str(error),retry_after=error.retry_after),429,{'Retry-After':str(error.retry_after)}
        return jsonify(message=str(error)),400

    @bp.get('/documents')
    def documents():
        with provider()['service'].product.connect() as db:
            return jsonify(documents=legal.current(db,legal.CLIENT_DOCS))

    @bp.post('/code')
    def code():
        data=body()
        result=provider()['service'].people.request_code(data.get('phone'),request.remote_addr or '',data.get('documents'))
        return jsonify({key:result[key] for key in ('challenge_id','expires_at','ready','retry_after')}),202 if result['ready'] else 503

    @bp.post('/token')
    def token():
        data=body()
        key=provider()['service'].people.issue_token(data.get('phone'),data.get('challenge_id'),data.get('code'),data.get('documents'))
        return jsonify(access_token=key,token_type='Bearer')

    @bp.delete('/token')
    def revoke():
        auth=request.authorization
        if not auth or auth.type.lower()!='bearer' or not provider()['service'].people.revoke(auth.token):
            return jsonify(message='Требуется действительный токен'),401
        return '',204

    return bp
