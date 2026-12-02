# Contract Analyzer Enterprise

Projeto para revisão rastreável de contratos B2B com decisões humanas. A base
atual oferece inspeção DOCX pela CLI e pela API autenticada, com revisões
persistentes e processamento por um worker recuperável.

## Pré-requisitos

- Python 3.14 e [uv](https://docs.astral.sh/uv/) para execução local. O arquivo `.python-version` fixa a versão 3.14.4.
- Docker e Docker Compose para execução em container.

## Instalação local

Na raiz do projeto, instale as dependências e crie o ambiente virtual:

```bash
uv python install
uv sync --locked --dev
```

O comando instala o pacote da aplicação em modo editável e as dependências de desenvolvimento. A instalação usa o backend Hatchling e permite importar o pacote sem definir `PYTHONPATH`.

Para conferir se o arquivo de lock está atualizado em relação ao `pyproject.toml`:

```bash
uv lock --check
```

Para gerar a wheel e o sdist em `dist/`:

```bash
uv build --no-sources
```

## Configuração

Para usar o Docker Compose, crie o arquivo local de configuração a partir do exemplo:

```bash
cp .env.example .env
```

`APP_LOG_LEVEL` aceita `DEBUG`, `INFO`, `WARNING` e `ERROR` (padrão `INFO`).
O Compose lê `POSTGRES_PASSWORD` do mesmo arquivo para o banco e os clientes.
Use o valor de exemplo apenas em desenvolvimento local. Mantenha o `.env`
fora do Git. Em ambiente compartilhado use TLS, um segredo próprio, cookie
seguro e credenciais de banco com privilégios de runtime separados da migração.

O Compose define `APP_DATABASE_URL` e `APP_STORAGE_ROOT` internamente.
O exemplo coloca `APP_SESSION_COOKIE_SECURE=false` para desenvolvimento HTTP
em loopback. O padrão é `true`. Na execução nativa, defina as variáveis no
ambiente do processo.

## Execução local

Na raiz do projeto, inicie a aplicação:

```bash
uv run python main.py
```

Para escolher o nível de log localmente:

```bash
APP_LOG_LEVEL=DEBUG uv run python main.py
```

A execução local escuta em `127.0.0.1:8000`. Use o Compose para a jornada
persistente no ambiente padrão, incluindo o worker assíncrono em Linux.

## Execução com Docker Compose

Na raiz do projeto, construa a imagem e inicie a pilha:

```bash
docker compose up -d --build
docker compose ps -a
```

O serviço `migrate` espera o PostgreSQL e conclui antes da API e do
worker. API e worker usam a mesma imagem, executam como usuário sem
privilégios e compartilham o volume de documentos. O banco tem volume
próprio e fica na rede interna. A API é publicada em loopback na porta
`APP_PORT` (padrão 8000).

Para usar a inspeção persistente, cadastre um usuário com senha interativa:

```bash
docker compose exec app python -m contract_analyzer_enterprise.identity create-user revisor
```

Em `http://127.0.0.1:8000/docs`, faça login em `POST /api/v1/auth/login`
com `username`, `password` e o cabeçalho `X-Login-Intent: login`.
A resposta cria a sessão e entrega o `csrf_token` para o cabeçalho
`X-CSRF-Token` das mutações autenticadas.

Crie o workspace em `POST /api/v1/workspaces`. Envie o principal e os
anexos em `POST /api/v1/workspaces/{id}/documents`, com uma chave
`Idempotency-Key` UUID e a versão esperada do workspace (`0` no
primeiro envio). Cada envio aceito cria uma versão completa, com
`principal` e zero ou mais campos `anexos`. A resposta `202`
identifica a inspeção para acompanhar em
`GET /api/v1/workspaces/{id}/inspections/{command_id}`.
O acesso a workspaces e downloads é limitado à conta que os criou.
Use `GET /api/v1/workspaces/{id}/documents/{revision_id}/original`
para baixar um original autorizado.

Para encerrar a pilha e continuar com os mesmos volumes na próxima execução:

```bash
docker compose down
```

### Operação e recuperação

```bash
docker compose ps -a
docker compose logs --tail 100 migrate worker
```

O Compose reinicia API, worker e banco após falhas de processo. A migração
deve aparecer com saída `0`. A fila usa heartbeat e o recuperador no worker
para recolocar jobs abandonados em processamento após o reinício, mesmo
sem nova requisição HTTP. Acompanhe a idade dos pendentes, a disponibilidade
do worker e as falhas finais. Consulte o estado da inspeção pela API e use
o identificador do comando para correlacionar os logs.

A fila permite até três tentativas por inspeção, somando falhas
transitórias e abandonos. O worker verifica a tentativa antes de publicar
o mapa ou confirmar o job. Se o mapa já foi publicado, a reentrega
reconhece o registro existente.

Mantenha os documentos e revisões referenciados enquanto existirem
inspeções associadas. Planeje o espaço para o histórico, os registros de
fila e os pares de backup. Guarde os backups fora do checkout, com acesso
restrito e prazo de retenção operacional definido.

O envio revalida a versão antes de publicar os originais. Em caso de
rollback, a limpeza remove somente os arquivos criados pelo envio que
continuarem sem referência. A publicação e a limpeza usam os mesmos
locks por hash. A validação dos DOCX ocorre antes dessa transação. Use
armazenamento separado para a CLI local.

Uma queda do processo entre publicação e commit, ou uma falha na
compensação, pode deixar originais sem referência ou arquivos
`.upload-*.tmp`. Pare API, worker e demais escritores do volume e faça
um backup. Liste os hashes protegidos no banco:

```bash
docker compose exec -T db psql -X -At -v ON_ERROR_STOP=1 \
  -U contract_analyzer -d contract_analyzer \
  -c 'SELECT DISTINCT sha256 FROM cae_domain.document_revisions ORDER BY sha256'
```

Em `originals/`, preserve todo `<sha256>.docx` da lista, inclusive os
de revisões antigas. Revise e remova apenas os `<sha256>.docx` que
faltarem na lista e os temporários `.upload-*.tmp` abandonados. Use o
banco correspondente ao volume e confirme que a consulta terminou com
sucesso antes de remover arquivos.

Sessões e contadores de login deixam de valer
após o vencimento. Remova as linhas com `expires_at <= now()` das tabelas
`cae_domain.sessions` e `cae_domain.login_limits` na manutenção SQL.
Para uma instalação fora do loopback, configure TLS, cookies seguros
e credenciais próprias antes de usar documentos reais.

### Backup e ensaio de restauração

Em uma janela sem escritores, pare API e worker antes de capturar o banco
e o volume. Guarde os dois arquivos como um par:

```bash
backup_dir="$(mktemp -d ../cae-backup.XXXXXX)"
backup_dir="$(cd "$backup_dir" && pwd)"
docker compose stop app worker
docker compose exec -T db pg_dump -U contract_analyzer -d contract_analyzer -Fc -f /tmp/cae.dump
docker compose cp db:/tmp/cae.dump "$backup_dir/postgres.dump"
docker compose exec -T db rm /tmp/cae.dump
docker compose run --rm --no-deps --user root -v "$backup_dir:/backup" app \
  tar -C /data/documents -czf /backup/documents.tar.gz .
docker compose start worker app
```

Restaure o par em um projeto Compose novo, com volumes vazios e a mesma
versão da aplicação. Um dump pode conter sessões revogadas depois do
backup. Limpe a tabela de sessões com a API e o worker parados e exija
novo login após a restauração. O exemplo usa uma porta alternativa.

```bash
(
  set -e
  docker compose -p cae-restore build app
  docker compose -p cae-restore up -d --wait db
  docker compose -p cae-restore cp "$backup_dir/postgres.dump" db:/tmp/cae.dump
  docker compose -p cae-restore exec -T db pg_restore --exit-on-error \
    -U contract_analyzer -d contract_analyzer /tmp/cae.dump
  docker compose -p cae-restore exec -T db psql -X -v ON_ERROR_STOP=1 \
    -U contract_analyzer -d contract_analyzer \
    -c 'TRUNCATE TABLE cae_domain.sessions'
  docker compose -p cae-restore exec -T db rm /tmp/cae.dump
  docker compose -p cae-restore run --rm --no-deps --user root \
    -v "$backup_dir:/backup:ro" app \
    tar --numeric-owner -C /data/documents -xzf /backup/documents.tar.gz
  APP_PORT=8001 docker compose -p cae-restore up -d
)
```

Confira que uma sessão anterior é recusada e que um novo login permite
consultar o workspace, o andamento, o mapa e o SHA-256 dos originais
restaurados. Encerre o projeto de ensaio após a conferência.

## Verificação da API

Com a aplicação em execução, consulte a rota de saúde:

```bash
curl http://127.0.0.1:8000/healthz
```

A resposta esperada é `{"status":"ok"}`, com status HTTP 200. A rota verifica a resposta do processo HTTP; ela não consulta serviços externos.

## Inspeção local de DOCX

Na raiz do projeto, execute com as amostras sintéticas:

```bash
uv run python -m contract_analyzer_enterprise.documents tests/fixtures/docx/contract_reference.docx --anexo tests/fixtures/docx/related_reference.docx --storage .docx-inspection --output .docx-inspection/mapa.json
```

`--anexo` pode ser repetido. O relatório JSON registra papéis, revisões,
unidades, projeções, eventos e limitações. Os originais validados ficam
em `originals/<sha256>.docx` dentro do armazenamento indicado.
Cada objeto é publicado sem substituir um arquivo existente. Escolha
um caminho novo para cada relatório e use um volume local com suporte a
hard links. A pasta `.docx-inspection/` é ignorada pelo Git.

O mapa lê OOXML Transitional no corpo principal. Registra parágrafos,
títulos por nível de estrutura, tabelas, linhas e células físicas.
Mantém referências de numeração, espaços, tabs e quebras de texto.
As projeções separam inserções e exclusões textuais simples.
O marcador de paginação calculada `w:lastRenderedPageBreak` preserva
o texto e seus offsets. O `w:br` de quebra de texto acrescenta uma quebra
de linha.
Comentários clássicos são eventos. Metadados modernos, movimentações,
revisões estruturais e outras construções fora do suporte são
inventariados. Tabelas mescladas e aninhadas recebem indicações de
limitação, preservando a ordem dos elementos físicos lidos.

As âncoras usam offsets Unicode de base zero, com fim exclusivo.
Cada intervalo vincula hash de revisão, parte, unidade e projeção aos
segmentos XML correspondentes. Projeções incompletas recusam âncoras.
Texto com `w:vanish` permanece no mapa. A projeção que o contém fica
incompleta quando a propriedade está ativa ou a visibilidade herdada
é incerta. O leitor considera os padrões do documento e os estilos
aplicáveis de parágrafo, caractere e tabela. Uma desativação direta de
`w:vanish` prevalece sobre a herança dessa propriedade.
A limitação indica o run e sua parte XML.
Propriedades em `mc:AlternateContent`, diretas ou herdadas de estilos
e padrões aplicáveis, deixam as projeções afetadas incompletas.
Essa incerteza persiste mesmo com `w:vanish` desativado diretamente.
Revisões dentro de comentários têm limitação com localização XML.
Campos complexos preservam o texto cacheado e bloqueiam âncoras por
todo o intervalo afetado, incluindo parágrafos intermediários e campos
aninhados. Delimitadores incompletos ou ambíguos ampliam a limitação
ao trecho cuja interpretação permanece incerta.
A cobertura do relatório se refere à leitura. Alteração, reconciliação
e clean ficam para os incrementos da jornada Word.

Os limites iniciais são 8 anexos, 32 MiB de entrada por DOCX, 64 MiB
de entrada somada, 2.048 entradas ZIP por pacote e até 250 mil nós
XML por inspeção. O pacote tem teto de 64 MiB expandidos e 32 MiB
por entrada. A ancoragem de comentários tem limite de 32 intervalos
simultâneos e 50 mil trechos projetados por documento. Conteúdo ativo,
como macros e objetos incorporados, é recusado. Links externos HTTP,
HTTPS e mailto são inventariados sem expor seus destinos. O comando
funciona offline.

## Testes e lint

```bash
uv run --no-sync ruff format --check .
uv run --no-sync task test
```

Para incluir os testes de persistência e recuperação, defina
`CAE_TEST_DATABASE_URL` para um banco PostgreSQL descartável e sem worker
externo ativo. A suíte aplica migrações, cria dados sintéticos e inicia
seus próprios processos de worker. O CI configura esse banco no job
`quality`.

A tarefa executa o lint e os testes sem depender de `.env` pessoal,
credenciais ou serviços de negócio. A cobertura é informativa, sem
percentual mínimo, e o relatório local fica em `htmlcov/index.html`.
Os testes cobrem a fundação HTTP e a ingestão, projeções e âncoras DOCX.
Para executar apenas o lint ou listar os testes coletados, use:

```bash
uv run --no-sync task lint
uv run --no-sync pytest --collect-only -q
```

## Integração contínua

O workflow `CI` do GitHub Actions executa em pull requests para `main`, em pushes na `main` e manualmente pela aba Actions.

- **quality** instala o Python definido em `.python-version`, as dependências
  com `uv sync --locked --dev`, verifica a formatação, executa `task test`
  e constrói as distribuições com `uv build --no-sources`. Instala a wheel
  em um ambiente isolado e, fora do checkout e sem `PYTHONPATH`, importa a
  aplicação com `APP_LOG_LEVEL=INVALID` e executa
  `python -I -m contract_analyzer_enterprise.documents`. O smoke usa
  `contract_reference.docx` e `related_reference.docx` e confere os papéis
  `primary` e `attachment` no relatório e os bytes e SHA-256 dos dois
  originais. Relatório e armazenamento ficam em um diretório temporário
  removido ao final. `quality` é o check exigido para a branch `main`.
- **Docker e health check:** utiliza `.env.example`, valida o Compose, constrói e inicia o container e verifica a resposta de `GET /healthz` pela porta publicada no host.

## Origem e arquitetura

A arquitetura da v1.0 está em [DESIGN.md](DESIGN.md).

- [RFC #62](https://github.com/campos-labs/project-hub/issues/62),
  [ADR #110](https://github.com/campos-labs/project-hub/issues/110) e
  [DESIGN aprovado](https://github.com/campos-labs/project-hub/pull/111).
- [Bootstrap #1](https://github.com/campos-labs/contract-analyzer-enterprise/issues/1)
  e [evolução 1.x #2](https://github.com/campos-labs/contract-analyzer-enterprise/issues/2).
- Template [python-project-template](https://github.com/campos-labs/python-project-template),
  referência gerada `251fdadf2368c3748e47c39b58f7fceda95a5c30`.
- POC, spike, fixtures e evidências permanecem no
  [project-hub](https://github.com/campos-labs/project-hub/tree/6c301455fce7a182a044ea5f44bba88e8f6731c2/docs/rfcs/006-contract-analyser-enterprise/research).
  A origem dos DOCX reutilizados está em [testes de inspeção](tests/fixtures/docx/README.md).

[Governança](https://github.com/campos-labs/.github/blob/main/CONTRIBUTING.md) ·
[Segurança](https://github.com/campos-labs/.github/blob/main/SECURITY.md) ·
[MIT](LICENSE)
