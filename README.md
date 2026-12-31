# Contract Analyzer Enterprise

Projeto para revisão rastreável de contratos B2B com decisões humanas. A base
atual oferece inspeção DOCX, revisão FULL e FOCAL e decisões por alçada
no portal autenticado, com histórico e retomada persistentes.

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
em loopback. O padrão é `true`. O Compose usa o `.env` para interpolar as
variáveis encaminhadas a cada serviço. Na execução nativa, exporte as
variáveis ou passe-as no comando. A aplicação lê o ambiente na inicialização.

| Variável | Padrão | Uso |
| --- | ---: | --- |
| `APP_SESSION_DURATION_SECONDS` | 28800 | Expiração no banco e `Max-Age` de sessões novas. Navegadores podem limitar quanto tempo mantêm o cookie. |
| `APP_LOGIN_RATE_LIMIT_WINDOW_SECONDS` | 300 | Janela de buckets de login novos ou renovados após expiração. |
| `APP_LOGIN_ATTEMPTS_PER_USER` | 8 | Cota por nome de usuário. |
| `APP_LOGIN_ATTEMPTS_PER_ADDRESS` | 25 | Cota por endereço, avaliada primeiro. As duas cotas podem ser ajustadas independentemente. |
| `APP_PASSWORD_MIN_LENGTH` | 15 | Mínimo em caracteres para novas contas, de 15 a 256. O ambiente pode aumentar a exigência, respeitando o piso de 15. |
| `APP_PASSWORD_CHECK_CONCURRENCY` | 2 | Verificações de senha simultâneas por processo da API. |
| `APP_UPLOAD_CONCURRENCY` | 2 | Envios documentais simultâneos por processo da API. |
| `APP_DB_POOL_MIN_SIZE` | 1 | Conexões iniciais do pool de negócio por processo da API ou do worker. |
| `APP_DB_POOL_MAX_SIZE` | 5 | Máximo de conexões no pool de negócio por processo. |
| `APP_DB_POOL_ACQUIRE_TIMEOUT_SECONDS` | 5 | Espera por conexão do pool de negócio. |
| `APP_DB_POOL_STARTUP_TIMEOUT_SECONDS` | 30 | Espera pelas conexões iniciais do pool de negócio. |
| `APP_QUEUE_POOL_MIN_SIZE` | 1 | Conexões iniciais do pool da fila. |
| `APP_QUEUE_POOL_MAX_SIZE` | 4 | Máximo de conexões no pool da fila. |
| `APP_QUEUE_POOL_ACQUIRE_TIMEOUT_SECONDS` | 30 | Espera por conexão do pool da fila. |
| `APP_WORKER_CONCURRENCY` | 1 | Inspeções simultâneas por worker. |
| `APP_WORKER_FETCH_POLL_INTERVAL_SECONDS` | 1 | Intervalo de polling por novos jobs. |
| `APP_WORKER_HEARTBEAT_INTERVAL_SECONDS` | 2 | Intervalo entre atualizações de heartbeat. |
| `APP_WORKER_STALLED_AFTER_SECONDS` | 15 | Idade do heartbeat para considerar o worker abandonado. |
| `APP_WORKER_REAPER_INTERVAL_SECONDS` | 3 | Intervalo entre rodadas de recuperação. |
| `APP_INSPECTION_MAX_ATTEMPTS` | 3 | Total de tentativas, incluindo a inicial. Com `1`, a inspeção tem uma única tentativa. |
| `APP_INSPECTION_RETRY_DELAY_SECONDS` | 5 | Atraso para reagendar após falha transitória ou abandono. `0` permite reagendamento imediato. |

Os timeouts de pool e o intervalo de polling aceitam segundos fracionários
positivos. Os demais campos da tabela usam inteiros. O mínimo de cada pool
deve ser positivo e caber no máximo. Dimensione conexões por réplica e
reserve uma conexão adicional de `LISTEN` por worker. A instalação inicial
da fila também pode abrir seu pool. O driver controla o timeout de conexão
física por `connect_timeout` no DSN ou `PGCONNECT_TIMEOUT`. A abertura inicial
do pool da fila usa os 30 segundos do conector Procrastinate.

Use a mesma política de login nas réplicas que compartilham os buckets e
a mesma política de recuperação nos workers da fila. Sessões já emitidas
mantêm sua expiração. Buckets ativos mantêm a expiração gravada e usam as
cotas atuais. Mudanças na janela valem para buckets novos ou renovados após
expiração. O cabeçalho `Retry-After` informa os segundos restantes para
expirar o primeiro bucket que bloqueou a requisição, avaliando endereço
antes de usuário. O mínimo de senha vale no provisionamento e o verificador
continua aceitando os digests existentes. Ambientes com
`APP_PASSWORD_MIN_LENGTH` entre 1 e 14 devem elevar o valor para pelo menos
15 antes da atualização.

Os formatos de credenciais e tokens, a proteção dos cookies e os limites
de senha no login e de bytes no corpo seguem a política da aplicação.
Os tetos de anexos e tamanho por DOCX também fazem parte do schema
persistido. Os demais limites de entrada e do parser preservam a validação
e o orçamento de processamento de originais já aceitos. O lote de
recuperação limita os locks adquiridos por transação. A parada graciosa
continua com 25 segundos no worker e o Compose dá 35 segundos antes da
parada forçada. Altere esses dois tempos em conjunto se a implantação
precisar de outro orçamento de desligamento.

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

Para executar a jornada persistente nativamente com PostgreSQL disponível,
configure o mesmo DSN e caminho de armazenamento nos terminais da API e do
worker. Por exemplo, após definir `APP_DATABASE_URL` no ambiente:

```bash
export APP_STORAGE_ROOT="$PWD/.cae-data"
export APP_SESSION_COOKIE_SECURE=false # HTTP local em loopback
uv run python -m contract_analyzer_enterprise.migrate
APP_PASSWORD_MIN_LENGTH=18 uv run python -m contract_analyzer_enterprise.identity create-user operador
# Inicie os dois processos em terminais que compartilhem as variáveis acima.
APP_SESSION_DURATION_SECONDS=3600 uv run python main.py
APP_WORKER_CONCURRENCY=2 uv run python -m contract_analyzer_enterprise.worker
```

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
A gestão do workspace e os downloads são exclusivos da conta criadora.
Use `GET /api/v1/workspaces/{id}/documents/{revision_id}/original`
para baixar um original autorizado.

Para encerrar a pilha e continuar com os mesmos volumes na próxima execução:

```bash
docker compose down
```

### Portal de revisão contratual

Configure `APP_REVIEW_PUBLISHER_USERNAME` com o nome da conta que pode
publicar e retirar regras. Forneça `APP_GEMINI_API_KEY` ao worker para
habilitar o Gemini. `APP_GEMINI_MODEL` seleciona o modelo congelado nas
novas execuções. O padrão é `gemini-4-hydrogen`, com `gemini-4-neon` e
`gemini-4-carbon` disponíveis para avaliação. `APP_REVIEW_INPUT_BYTE_LIMIT`
limita o contexto por etapa (3.000–18.000 bytes) e `APP_REVIEW_MAX_CALLS`
limita as tentativas por revisão (1–18). O padrão usa os limites superiores.
Use apenas documentos autorizados para envio ao
provider. Para uma demonstração, prefira DOCX sintéticos.

1. Crie as contas `revisor` e `publicador` com o comando
   `identity create-user` acima. Use `publicador` na configuração de
   publicação e abra `http://127.0.0.1:8000/portal`.
2. Como revisor, crie um workspace, envie o principal e o anexo e salve
   o rascunho com instrução, texto da fonte e vigência.
3. Em outra sessão do navegador, entre como publicador e publique a
   versão. Volte ao workspace e escolha **FULL** para avaliar as regras
   do workspace ou **FOCAL** para selecionar a regra e o trecho inicial.
   Confira a parte representada e os números contratuais dos anexos.
   O portal sugere a numeração pelo título inicial. Informe números
   distintos de 1 a 8 quando o título não identificar os arquivos.
   O número, a revisão e o hash ficam congelados juntos. A API recebe
   `annexes` na ordem de upload (por exemplo, `[2, 1]`). Um anexo único
   sem título numerado assume 1 por padrão. Conflitos com o título,
   duplicatas ou múltiplos anexos sem identificação impedem o envio.
4. Em **Resultados de revisão**, abra a execução para consultar a
   conclusão, as citações e uma substituição, quando houver.

Remissões como `Anexo I §18` e `§18 do Anexo I` incluem o corpo,
subitens decimais e texto de tabelas simples até a próxima seção de
mesmo nível ou superior. A consolidação recupera esses trechos originais.
Destinos ausentes, repetidos, incompletos ou acima do orçamento impedem
uma conclusão semântica segura. Formatos livres, numeração automática e
limites implícitos de seção exigem conferência. A cobertura global continua
parcial se houver limitações, mesmo com cálculos independentes concluídos.

A parte (`party`) pode ser `contratante` ou `contratada`. Regras sem parte
valem para ambas. Sem a seleção, políticas específicas ficam pendentes.
O campo `applicable_term` serve para localizar ocorrências por palavra
ou frase, sem excluir uma regra por ausência de texto. A busca normaliza
espaços e Unicode em cópia, preservando as citações originais.

Para versões de uma regra da mesma parte, use a mesma chave. A maior
precedência vigente prevalece. Empates ficam pendentes de resolução. O
registro de publicação, a janela de vigência e a alçada aparecem na
avaliação. A API aceita verificações determinísticas estruturadas no campo
`check` da regra, com alvos exatos no recorte e cadastro homologado.
Em `document_position`, 0 identifica o principal e 1 a 8 o número
contratual do anexo. Regras do fluxo 1 com filtro textual ou verificação
estruturada exigem revisão e republicação para evitar uma troca silenciosa
de alvo ou de aplicabilidade.
No FOCAL, somente a versão selecionada pode ser avaliada. Se ela perder
precedência ou pertencer à outra parte, nenhuma substituta é acionada.
Quantidades como `1.500 unidades` continuam no corpo da seção. Para
referenciar uma seção com essa numeração, use um título inequívoco
como `§1.500. Capacidade` ou `1.500. Capacidade`.
Conclua jobs pendentes antes da atualização para o fluxo 4. Resultados
anteriores continuam legíveis. Execuções com versão incompatível ficam
indisponíveis e precisam ser solicitadas novamente.

Para comparar evidências, use um principal sintético com prazo de 45 dias
para o Serviço A e uma fonte de 30 dias que permita exceções contratuais.
Crie duas variantes de anexo com a exceção para A ou B sob a seção
`§2`. Após a retirada
da fonte, uma nova execução deve indicar evidência insuficiente e zero
tentativas do modelo. As execuções anteriores continuam no histórico.

### Decisões e retomada

O dono do workspace é o revisor. Para atribuir alçada a outra conta local,
o operador usa o UUID em **Documentos → Identificador para atribuir responsável**.
Com as migrações aplicadas, substitua o UUID de exemplo e execute no Compose.

```bash
docker compose exec app python -m contract_analyzer_enterprise.identity create-user responsavel
docker compose exec app python -m contract_analyzer_enterprise.identity grant-approver responsavel 00000000-0000-0000-0000-000000000001
```

Para retirar a alçada use `revoke-approver` com os mesmos argumentos. O
responsável vê os achados, evidências e decisões de todas as revisões com
espera humana desse workspace, inclusive as históricas. A atribuição não
libera downloads, upload, publicação de regras ou novas análises. Publicar
regras ou operar a infraestrutura não confere alçada de negócio.

1. Crie uma regra com alçada de responsável e outra de revisor. Após a
   publicação e a revisão, abra **Resultados de revisão**. A inspeção do
   DOCX também permite consultar comentários e revisões detectados, sem IA.
2. Reconheça ou rejeite cada achado com justificativa. Se houver proposta,
   reconhecê-lo abre uma decisão separada sobre a redação. Rejeitar o
   achado encerra esse item e conserva o resultado original.
3. Em outra sessão, o responsável abre **Revisões sob sua responsabilidade**.
   Pode decidir em ambas as alçadas e conceder exceção justificada em vez
   de aprovar uma alteração. Propostas sobrepostas não podem ser aprovadas
   juntas na mesma execução. O proprietário pode gerar a cópia após a retomada.
   Nenhuma ação aprova o contrato.

A caixa usa `GET /api/v1/decision-inbox`. Consulte
`/api/v1/workspaces/{workspace_id}/reviews/{run_id}/decisions` e envie
`POST` ao mesmo recurso com `policy_id`, `digest`, `action` e `justification`.
Use CSRF e uma `Idempotency-Key` UUID por comando. Reenvie a mesma chave
apenas com o mesmo conteúdo. Cada decisão identifica o autor, papel,
instante e o alvo vinculado aos documentos, regra, evidências e resultado.
Mudanças de documento ou perda de elegibilidade exigem nova revisão.
A caixa e os detalhes sinalizam `requires_review` mesmo quando a fonte
é retirada após a aprovação. O histórico continua disponível. Uma proposta
que se sobrepõe à aprovação invalidada exige nova revisão. É possível
decidir achados independentes, mas o bloqueio impede agendar a retomada.

Ao criar uma revisão, envie `mode` com `focal` ou `full`. A omissão retorna
HTTP 422. Jobs antigos já aceitos sem modo preservam a execução original.
Para decidir sobre um resultado legado, solicite uma nova revisão.

A publicação com achados grava o resultado e a interrupção na thread
`decisions:{run_id}` na mesma transação PostgreSQL. A espera libera o
worker. Cada regra avança de forma independente. Só a última decisão
necessária agenda `reviews.resume`, na transação da decisão. A retomada
confere a posse do job e conclui o checkpoint e o estado da revisão
juntos, sem chamar o modelo. A conclusão do checkpoint não restaura a
elegibilidade perdida após o agendamento. Se a retomada estiver pendente
e o job estiver ausente ou em estado terminal, a caixa e os detalhes
exibem `failed`. Preserve o histórico e o checkpoint para diagnóstico.

### Gerar Word com alterações

Aplique a migração `008_redlines.sql` com o comando de migração do projeto.
Na revisão corrente, após a conclusão das decisões, o proprietário pode
conferir as alterações aprovadas e selecionar **Gerar Word com alterações**.
O portal oferece o DOCX e um manifesto interno com hashes dos documentos,
das propostas e do arquivo gerado, além dos identificadores das decisões.
A cópia preserva comentários anteriores e pode conter metadados pessoais.
Confira o arquivo antes de compartilhar. O manifesto é de uso interno.

Antes de gerar, confira o inventário do principal e os trechos impedidos.
Para enviar uma mensagem sobre a alteração, marque a opção junto à proposta
e escreva até 1.000 caracteres em uma linha. A justificativa da decisão
permanece interna. O comentário é visível no Word e também no manifesto.
Ele abrange a exclusão e a inserção para acompanhar o texto se a outra
parte aceitar ou rejeitar a mudança. Confira o texto antes da publicação,
pois a cópia é única por revisão.

O Writer substitui trechos em parágrafos do corpo e células simples do
principal. Pode unir segmentos contíguos com formatação compatível.
A proposta preserva palavras e números inteiros ao reduzir o texto comum
antes do cálculo do hash. Tabulações, outros nós de texto e marcadores de
paginação adjacentes são preservados. O Writer registra exclusões e inserções
com autoria técnica, ativa o controle de alterações e confere as projeções
anterior e proposta. Uma operação incompatível bloqueia a cópia inteira.
Não edite trechos com estilos mistos, eventos sobrepostos, proteção ativa
ou configurações de rastreamento não reconhecidas.

Conclua os jobs de análise em andamento antes de atualizar para o fluxo
v5. Os resultados históricos preservam as propostas originais. A leitura
mantém as limitações de metadados modernos de comentários no relatório.
Somente listas reconhecidas sem conteúdo textual deixam de bloquear a
avaliação semântica. Estruturas desconhecidas e partes materiais sem
interpretação continuam limitando a cobertura.
Quando um campo complexo sem aninhamento está inteiramente
delimitado dentro de uma única exclusão rastreada, as duas projeções
do parágrafo permanecem incompletas. Os demais parágrafos independentes
podem ser consultados. Delimitadores ambíguos entre revisões mantêm o
bloqueio conservador. O leitor não executa instruções de campos.

O comando é explícito e síncrono, separado de `reviews.resume`. Em
`/api/v1/workspaces/{workspace_id}/reviews/{run_id}`, use `POST /redline`
com CSRF, `Idempotency-Key` UUID e `review_digest` obtido em `GET /decisions`.
Use `GET /redline` para conferir o inventário e a publicação existente.
O campo opcional `comments` no POST associa o SHA-256 da proposta aprovada
à mensagem pública. Uma repetição com mensagens diferentes retorna 409.
Cada revisão tem uma única cópia imutável, inclusive após nova solicitação
com chave diferente. Use `GET /redline/{sha256}` para o download. A API
revalida a revisão, as fontes e a alçada antes de publicar e de baixar.

O volume guarda as cópias em `redlines/originals/`, separadas dos originais
recebidos. Inclua o volume inteiro no backup. Após queda entre gravação e
commit, repita a solicitação. Uma cópia idêntica pode ser reutilizada.
Arquivos sem manifesto não ficam disponíveis pela API. Antes de remover
resíduos, pare os escritores e confira todos os hashes com
`SELECT manifest->>'sha256' FROM cae_domain.redlines`. Se faltar uma cópia
já registrada ou houver corrupção, restaure o par banco e volume.

### Devoluções e histórico

Antes de atualizar, deixe os jobs de revisão em andamento terminarem.
Aplique `009_returns.sql` pelo migrador antes de iniciar API e worker da
nova versão. O workflow 6 altera a leitura de revisões comentadas. Uma
execução antiga interrompida não continua com o novo plano. Os resultados
persistidos continuam disponíveis.

Em **Devoluções e histórico**, o proprietário ativo seleciona a cópia de
origem e envia o principal recebido. Por padrão, a devolução conserva os
anexos daquela rodada. Para acrescentar, substituir ou retirar anexos,
confirme o conjunto completo e a numeração contratual. A troca de apenas
um anexo também requer nova versão. A alçada de aprovação isolada não
concede acesso aos arquivos.

O recebimento guarda uma candidata sem substituir a versão atual nem
chamar o modelo. Confira original, enviado e recebido. Para um retorno
antigo, confira também o que mudará frente à versão atual. Se a numeração
de anexos atuais não estiver confirmada, confira os originais manualmente.
A comparação é calculada sob demanda e limitada a 1.500 blocos por documento,
500 diferenças por comparação e 3.000 caracteres por trecho exibido.
Repetições, deslocamentos, estilos herdados, comentários e eventos do Word
podem exigir conferência nos arquivos. Não há renderização completa de
estilos ou garantia de correspondência por posição ou ID do Word.

**Adotar como versão atual** agenda uma inspeção sem IA e torna as análises
anteriores históricas. Se a versão mudar durante a conferência, atualize a
comparação. A análise posterior é solicitada separadamente, sem transferir
aprovações. Um aceite parcial pode ser recebido e adotado para investigação.
A adoção não resolve marcas pendentes nem autoriza consolidar o contrato.
A redação personalizada continua no Word. A geração de clean e o
encerramento revalidado pertencem à #27.

API em `/api/v1/workspaces/{workspace_id}/returns`, com sessão do
proprietário, proteção CSRF e `Idempotency-Key` nos comandos.

- `GET` lista envios, manifestos e devoluções. Os arquivos históricos em
  `GET /sources/{run_id}/word` e `GET /sources/{run_id}/files/{position}`
  preservam os bytes de origem mesmo após perda de elegibilidade para
  exportação corrente. A posição zero é o principal.
- `POST` multipart recebe `run_id`, `principal` e, se
  `replace_attachments=true`, arquivos `attachments` e seus números
  de 1 a 8 separados por vírgulas em `annex_numbers`. Lista vazia com
  substituição explícita remove os anexos.
- `GET /{id}` compara a candidata. `GET /{id}/files/{position}` baixa
  seus documentos. `POST /{id}/adopt` exige `expected_version` e,
  se a origem for antiga, `confirm_outdated=true`. Repita o mesmo comando
  e chave após perda da resposta. Outra adoção concorrente exige nova
  conferência. Inclua candidatas ainda não adotadas na retenção e no backup.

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

Por padrão, a fila permite até três tentativas por inspeção, somando falhas
transitórias e abandonos. Mantenha folga entre heartbeat e abandono para
atrasos de banco e agendamento. A cadência do recuperador, o backlog e o
atraso de retry também afetam o tempo até a próxima execução. O worker
verifica a tentativa antes de publicar o mapa ou confirmar o job. Se o mapa
já foi publicado, a reentrega reconhece o registro existente.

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
  -c 'SELECT sha256 FROM cae_domain.document_revisions UNION SELECT sha256 FROM cae_domain.return_files ORDER BY sha256'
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
A cobertura do relatório se refere à leitura. O Writer tem suporte próprio
conforme a seção de geração. Reconciliação e clean ainda não estão disponíveis.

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
