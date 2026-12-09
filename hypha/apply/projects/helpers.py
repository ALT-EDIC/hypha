class StrChoice(str):
    def __new__(cls, data='', **kwargs):
        return super(StrChoice, cls).__new__(cls, data)

    def __init__(self, data='', **kwargs):
        super().__init__()
        for key, value in kwargs.items():
            setattr(self, key, value)
