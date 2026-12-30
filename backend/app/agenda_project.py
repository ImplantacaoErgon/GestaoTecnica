"""
Calendário de trabalho no nível de MINUTO, com as mesmas contas do Microsoft
Project (início/término com hora, almoço, dias sem expediente). Usado por
cronograma_export_msproject.py: o nosso banco só guarda DATAS, e o Project
recalcula tudo a partir de início + duração + calendário — então o exportador
precisa saber de antemão onde o Project vai colocar cada tarefa.
"""
from datetime import date, datetime, time, timedelta

INICIO_EXPEDIENTE = time(8, 0)


def como_data(v):
    if v in (None, ""):
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    return date.fromisoformat(str(v)[:10])


class Agenda:
    """Seg-sex, 08:00–12:00 e 13:00 até completar a jornada (jornadas de até
    4h não têm almoço), menos os dias em `sem_expediente`."""

    def __init__(self, horas_dia=8.0, sem_expediente=()):
        self.minutos_dia = int(round(float(horas_dia) * 60))
        manha = min(240, self.minutos_dia)
        self.blocos = [(480, 480 + manha)]
        if self.minutos_dia > 240:
            self.blocos.append((780, 780 + self.minutos_dia - 240))
        self.sem_expediente = frozenset(sem_expediente)

    def util(self, d):
        return d.weekday() < 5 and d not in self.sem_expediente

    def _blocos_do_dia(self, d):
        if not self.util(d):
            return []
        base = datetime.combine(d, time())
        return [(base + timedelta(minutes=a), base + timedelta(minutes=b)) for a, b in self.blocos]

    @property
    def fim_expediente(self):
        return (datetime.min + timedelta(minutes=self.blocos[-1][1])).time()

    def proximo_instante(self, dt):
        """Primeiro instante em que se pode COMEÇAR a trabalhar, a partir de dt."""
        while True:
            for a, b in self._blocos_do_dia(dt.date()):
                if dt < b:
                    return max(a, dt)
            dt = datetime.combine(dt.date() + timedelta(days=1), time())

    def somar(self, dt, minutos):
        """dt + minutos de trabalho. O resultado fica no FIM do bloco (17:00),
        não no começo do dia seguinte — igual ao Project."""
        if minutos < 0:
            return self.subtrair(dt, -minutos)
        restante = minutos
        while restante > 0:
            for a, b in self._blocos_do_dia(dt.date()):
                a = max(a, dt)
                if a >= b:
                    continue
                livre = (b - a).total_seconds() / 60
                if restante <= livre + 1e-6:
                    return a + timedelta(minutes=restante)
                restante -= livre
            dt = datetime.combine(dt.date() + timedelta(days=1), time())
        return dt

    def subtrair(self, dt, minutos):
        restante = minutos
        while restante > 0:
            for a, b in reversed(self._blocos_do_dia(dt.date())):
                b = min(b, dt)
                if b <= a:
                    continue
                livre = (b - a).total_seconds() / 60
                if restante <= livre + 1e-6:
                    return b - timedelta(minutes=restante)
                restante -= livre
            dt = datetime.combine(dt.date(), time())
            dt -= timedelta(seconds=1)
        return dt

    def entre(self, ini, fim):
        """Minutos de trabalho entre dois instantes."""
        total, d = 0.0, ini.date()
        while d <= fim.date():
            for a, b in self._blocos_do_dia(d):
                total += max(0.0, (min(b, fim) - max(a, ini)).total_seconds() / 60)
            d += timedelta(days=1)
        return total
