"""
Funções de dia útil compartilhadas pelos motores de cronograma (Caminho
Crítico, Rota da Folha Definitiva, Replanejamento, Edição em massa, Relatório
Executivo e exportação XML). O cálculo do caminho crítico está em
app/caminho_critico.py.
"""
from datetime import timedelta


def _dur_dias(prazo_horas, horas_dia_util):
    if not prazo_horas or prazo_horas <= 0:
        return 1
    return max(1, round(float(prazo_horas) / float(horas_dia_util)))


def _business_day_offset(base_date, non_working, n):
    """Data que fica n dias úteis após base_date (n=0 -> primeiro dia útil >= base_date)."""
    d = base_date
    count = 0
    while True:
        if d.weekday() < 5 and d not in non_working:
            if count == n:
                return d
            count += 1
        d += timedelta(days=1)


def dias_uteis_entre(data_inicio, data_fim, non_working=frozenset()):
    """Quantidade de dias úteis entre duas datas (>= 0; se data_fim < data_inicio,
    retorna a diferença negativa — quem chama decide o que fazer com atraso).
    Usada pelo relatório executivo (app/relatorio_executivo.py) para medir ritmo
    de execução (% concluído por dia útil decorrido) e reprojetar prazos."""
    if data_fim == data_inicio:
        return 0
    sinal = 1 if data_fim > data_inicio else -1
    d1, d2 = (data_inicio, data_fim) if sinal > 0 else (data_fim, data_inicio)
    count = 0
    d = d1
    while d < d2:
        if d.weekday() < 5 and d not in non_working:
            count += 1
        d += timedelta(days=1)
    return sinal * count
