"""A validation error that a web form can associate with a named control."""


class FieldError(ValueError):
    def __init__(self, field, message):
        super().__init__(message)
        self.field = field


def validation_response(error):
    result = {'status':'error', 'message':str(error)}
    if isinstance(error, FieldError):
        result['field'] = error.field
    return result
