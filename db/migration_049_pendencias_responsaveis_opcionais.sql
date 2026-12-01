-- Migração 049 (181ª rodada): responsáveis da pendência passam a ser opcionais.
--
-- Pedido do usuário (verbatim): "Na aba Pendências permita que esses campos
-- sejam nulos, pois nem toda pendência tem que ter os dois nomes".
--
-- Antes (migração 027) os dois eram NOT NULL. Continua valendo a regra de
-- lado quando informados (Consultoria só recurso 'Consultoria'; Cliente só
-- recurso não-Consultoria) — ver preparar_pendencia() em backend/app/main.py.
ALTER TABLE pendencias ALTER COLUMN responsavel_consultoria_id DROP NOT NULL;
ALTER TABLE pendencias ALTER COLUMN responsavel_cliente_id DROP NOT NULL;
