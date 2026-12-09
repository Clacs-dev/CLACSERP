from datetime import date, datetime, timedelta, timezone

# Angola: UTC+1 sem horário de verão. Quando houver empresas noutros fusos, passa a ser parâmetro da empresa.
LUANDA = timezone(timedelta(hours=1), "WAT")


def today() -> date:
    return datetime.now(LUANDA).date()
