# Manual de implantação e operação

Ambiente: `triodelicia-mensal4-2026` (271680307280), us-central1-a. Repositório: `pepepedrinho/S8_GCP_IaC_CICD_ToDoApp`. As operações atuais utilizam a **main**. As branches numeradas documentam marcos históricos e não devem ser usadas como referência operacional.

O bootstrap e a infraestrutura foram aplicados em 25/11/2026. Para apresentar a versão instalada, basta reativar as VMs existentes. Não é necessário executar Terraform ou repetir o deploy.

## Pré-requisitos e configuração

Para acionar os workflows, utilizar GitHub CLI autenticada ou **Actions → workflow → Run workflow → Branch: main**. A execução manual `Infrastructure → validate` verifica Terraform sem autenticar na GCP. Os fluxos de nuvem são exclusivamente manuais e compartilham o grupo de concorrência `todo-gcp-mutations`.

| Actions Variables | Actions Secrets |
| --- | --- |
| GCP_WIF_PROVIDER | MONGO_ROOT_PASSWORD |
| GCP_SERVICE_ACCOUNT | MONGO_APP_PASSWORD |
| DUCKDNS_DOMAIN=triodelicia.duckdns.org | DUCKDNS_TOKEN |
| — | CERTIFICATE_EMAIL |

Esses parâmetros já existem no repositório. CERTIFICATE_EMAIL guarda o contato ACME como configuração protegida, sem endereço pessoal fixo no código. Ansible lê esse valor do ambiente; na execução direta fora do Actions, fornecer a mesma variável de forma privada. O contato não é uma credencial de autenticação. Valores de secrets não devem ser copiados para código, relatórios ou logs. O script `scripts/configure-github.py` permite preparar uma instalação nova sem sobrescrever secrets existentes. As senhas MongoDB precisam permanecer compatíveis com os usuários persistidos; alterar apenas o arquivo de senha não atualiza a credencial no banco.

Em uma instalação nova, cadastrar também o contato ACME com `gh secret set CERTIFICATE_EMAIL -R pepepedrinho/S8_GCP_IaC_CICD_ToDoApp`, informando o valor na entrada protegida, e configurar os demais secrets da tabela.

OIDC emite credenciais temporárias para a conta de automação. A configuração e os limites de acesso estão em [segurança do bootstrap](seguranca-bootstrap.md). Não são necessárias chaves JSON de conta de serviço.

## Iniciar e encerrar a apresentação

```bash
gh workflow run operate.yml -R pepepedrinho/S8_GCP_IaC_CICD_ToDoApp --ref main -f operation=start
gh run list -R pepepedrinho/S8_GCP_IaC_CICD_ToDoApp --workflow operate.yml --limit 5
```

Acompanhar o run até sucesso. O fluxo liga primeiro o banco e depois a aplicação, prepara SSH temporário, inicia explicitamente os contêineres, atualiza o DuckDNS e confirma a resolução. O certificado válido é reaproveitado e um CRUD HTTPS verifica frontend, API e MongoDB.

Acessar **https://triodelicia.duckdns.org**. O IPv4 é efêmero, mas o domínio permanece fixo. Certbot utiliza HTTP-01 na porta 80, renovação e reload do Nginx; o dry-run seleciona o certificado desse domínio.

Ao terminar:

```bash
gh workflow run operate.yml -R pepepedrinho/S8_GCP_IaC_CICD_ToDoApp --ref main -f operation=stop
```

Conferir `todo-app=TERMINATED` e `todo-db=TERMINATED` no resultado e no GCP CLI. O limite nativo de 21600s/STOP por inicialização é proteção adicional. Discos, backups e estado Terraform permanecem após stop; a aplicação fica indisponível. Não existe reinício periódico.

## Saúde e diagnóstico

| Operação | Comportamento |
| --- | --- |
| `health` | Consulta estado e executa smoke público; requer ambiente ligado |
| `logs` | Consulta contêineres e serviço de backup; requer ambiente ligado |
| `diagnose` | Liga as duas VMs, coleta diagnóstico limitado e volta a desligá-las |
| `rollback` | Restaura a imagem/configuração anterior já existente e valida prontidão |
| `backup` | Executa o serviço systemd de backup; requer banco ligado |
| `restore` | Baixa uma cópia GCS e executa restauração isolada; requer banco ligado |

`/health/live` confirma o processo da API. `/health/ready` executa ping autenticado no MongoDB e retorna 503 quando o banco está indisponível. Uma resposta 200 somente na página não comprova integração.

Para API 503, conferir Mongo saudável, credencial persistida, IP privado e firewall 27017. Para TLS após mudança de IP, conferir DNS e logs Certbot. Em caso de memória insuficiente, coletar `free`, `docker stats --no-stream` e OOMs antes de alterar o dimensionamento. Não publicar portas administrativas para diagnosticar.

O healthcheck Mongo usa sonda TCP leve; readiness da API continua autenticada. A espera do Compose pela inicialização é limitada a 900s, com tolerância inicial de 600s no healthcheck para a primeira partida em e2-micro. Somente para o erro `timeout waiting for dependencies`, o Ansible faz uma confirmação independente via `docker inspect`, com até seis repetições e intervalo de 10s; cada consulta tem limite de 30s. Só avança com o contêiner em execução, saudável e sem OOM, mantendo as verificações posteriores de autenticação. Isso cobre a falha transitória da espera do Compose sem aumentar o timeout ou reiniciar o banco. A sonda continua exigindo o daemon final; uma resposta saudável permite avançar imediatamente, sem espera fixa. O transporte Ansible delega IAP/OS Login ao gcloud e permite 60s de negociação/resposta inicial do sudo. A repetição do transporte cobre apenas conflito transitório anterior ao SSH, sem repetir comandos arbitrários ou ignorar falhas de permissão.

Na VM privada, o Ansible consulta os índices `InRelease` dos repositórios habilitados pelo proxy antes de instalar pacotes. A ACL do Squid inclui o host exato `ppa.launchpadcontent.net`, necessário ao PPA `cloud-images/google-cloud` presente na imagem Ubuntu atual. Uma resposta HTTP 403 nessa sonda identifica um destino bloqueado sem ocultar a URL na mensagem genérica de atualização do APT.

Uma primeira inicialização interrompida pode ser recuperada pela [exceção localhost do MongoDB](https://www.mongodb.com/docs/manual/core/localhost-exception/) quando ainda não há usuários. Esse caminho não redefine usuários existentes, não desativa autenticação e não apaga o volume.

## Deploy e rollback

1. Confirmar CI aprovada e existência das duas imagens para o SHA desejado. PRs não publicam imagens.
2. Acionar **Configure and deploy**, na main, selecionando `image_version`: `latest` (padrão), `current` ou `custom`. Somente `custom` exige `image_commit` completo. Para selecionar manualmente a versão histórica validada, usar `custom` com `9a2747cac51ca262a0fcf2557f23da78558d9d21`.
3. Informar opcionalmente `comparison_commit=fa626deacdc5d0fffab1b82cdfcbeb64d720a456` para transferir a segunda versão de comparação.
4. Conferir Ansible, segunda execução sem alterações, HTTPS/CRUD/carga e parada final. O job tem até 80min para acomodar a configuração inicial e a segunda passagem nas e2-micro; a configuração tem limite de 40min e a verificação de idempotência, 30min. A identidade temporária é renovada antes da segunda passagem e do desligamento obrigatório, mantendo tokens de uma hora, sem ampliar permissões.

O runner autentica no GHCR e transfere as imagens por IAP. A credencial de registry permanece no runner. Uma implantação sem prontidão restaura a versão anterior e retorna erro. O rollback manual usa `release.previous.env` no host e também aguarda prontidão; manter duas versões e evitar prune indiscriminado.

**Seleção de imagens:**

- `latest`: procura a publicação bem-sucedida mais recente nos jobs de frontend e backend do **Validate** acionado por push na main. Uma validação de PR ou execução sem publicação não é candidata. O SHA publicado pode ser anterior ao HEAD da main.
- `current`: lê exclusivamente o objeto vigente `gs://triodelicia-mensal4-2026-todo-state/deployments/todo-app/current.json`, sem SSH, artifacts do Actions ou inicialização das VMs. Exige status válido, projeto/VM/região/repositório corretos e as duas referências de imagens para o mesmo SHA completo. Ausência, registro inválido, falha de acesso ou conflito de geração interrompem a seleção, sem recorrer a versões antigas.
- `custom`: valida o SHA completo informado em `image_commit`. Nas outras opções, esse campo é ignorado.

Todas as opções verificam os manifests das duas imagens no GHCR para o mesmo SHA antes de inicializar as VMs. A leitura de `current` autentica antes na GCP por OIDC. `comparison_commit`, quando informado, mantém a validação do SHA e a transferência da segunda versão; suas duas imagens também são verificadas antecipadamente. Os logs exibem a opção, o SHA resolvido e a origem, incluindo a geração do registro no Cloud Storage; `image-selection.json` e o contexto de deploy registram a seleção. As referências usadas no deploy e rollback continuam sendo tags com o SHA completo, sem tag mutável `latest`.

**Registro persistente:** o objeto usa o bucket privado e versionado já existente, em caminho separado dos estados `todo/main/`, `todo/bootstrap/` e do bucket de backups. O objeto vigente não tem expiração por idade; a regra existente de 30 dias remove apenas versões arquivadas. Artifacts de diagnóstico continuam com retenção de 14 dias e não participam da seleção de `current`.

Antes de iniciar o deploy, rollback ou acceptance, o fluxo grava status inválido. Só confirma o SHA após observar os containers em execução, conferir `release.env` e a versão/prontidão da API; no deploy, também exige correspondência com o SHA selecionado e a conclusão dos testes/idempotência. Os testes temporários de acceptance mantêm o registro inválido até uma nova observação final. Falha ou interrupção dessas operações deixa o registro inválido, inclusive quando o rollback automático do deploy não pôde ser comprovado. **Decommission** invalida antes do backup final e não confirma o registro, mesmo se o encerramento falhar; **Infrastructure → apply** também invalida antes de possíveis substituições das VMs/discos. Plan/validate e operações sem mudança de versão, como stop/backup/logs, preservam o registro. `start`, `health` e `recovery` podem revalidar o registro após conclusão dos testes e nova observação saudável; uma falha antes dessa confirmação não altera o SHA conhecido, pois essas operações não trocam imagens.

Cada atualização utiliza `ifGenerationMatch`; uma execução antiga não consegue confirmar seu SHA sobre uma invalidação posterior. O registro contém SHA, referências das duas imagens, escopo, data UTC e origem da execução, sem credenciais. Um registro válido pode ser consultado depois de meses com as VMs desligadas; não se promove uma versão arquivada como fallback. Se ainda não houver registro, usar `latest`/`custom` no primeiro deploy ou **Operate → health** para conferir uma instalação já em execução. `health` não liga VMs desligadas; uma futura reativação autorizada com **Operate → start** também pode confirmar a versão existente.

**Permissão do registro:** o grant `roles/storage.objectUser` de `todo-automation` foi aplicado após revisão do plano completo do bootstrap: uma adição, nenhuma alteração ou destruição de outros recursos. Sua condição restringe o acesso ao objeto exato `deployments/todo-app/current.json`, sem ampliar o acesso ao bootstrap, aos demais objetos ou aos backups e sem criar bucket/API/conta de serviço. O plano e o resultado do apply estão em [registro-versao-bootstrap.json](evidencias/registro-versao-bootstrap.json). Uma falha nessa permissão bloqueia o deploy antes de ligar as VMs. O objeto e suas pequenas versões arquivadas usam o armazenamento já existente e geram consumo de armazenamento/operações correspondente, sem novo serviço provisionado. Os SHAs históricos acima têm comprovação em [compatibilidade GHCR](evidencias/compatibilidade-ghcr.json), mas a disponibilidade atual é sempre verificada no registry.

**Verificação sem deploy:** executar **Validate release record access**, na main. O workflow usa OIDC como `todo-automation` para verificar leitura e substituição do registro e negar leitura do estado de bootstrap, sem iniciar VMs, usar Ansible ou executar Terraform. Um registro existente é preservado; se não existir, cria apenas um marcador inválido sem SHA. A confirmação de uma versão efetivamente implantada continua dependendo da observação dos containers nos fluxos de operação/deploy. Não é necessária permissão Token Creator adicional.

## Backup e restauração isolada

O timer `todo-backup.timer` agenda diariamente às 03:00 UTC, com `Persistent=true`. A execução pendente pode ocorrer após boot; VMs desligadas não produzem novas cópias. O serviço inicia e aguarda o MongoDB, tem prazo de dez minutos e compartilha lock de manutenção com start/restore.

O dump autenticado bloqueia brevemente gravações, gera archive/manifest e confere hashes. A validação para temporariamente o Mongo principal para caber em 1 GiB de RAM, restaura em outro volume sem rede e reinicia o banco por trap, inclusive em falha. A API pode retornar503 durante a manutenção. Somente cópias validadas são enviadas ao bucket privado, com retenção mínima/lifecycle de sete dias. Lifecycle não garante remoção no segundo exato.

**Operate → backup** executa o serviço. Para testar uma cópia, selecionar **Operate → restore**, informando `backup_object` real no formato `todo/todo-YYYYMMDDTHHMMSSZ.archive.gz`. O fluxo baixa archive/manifest, confere checksum e executa mongorestore isolado. Não é apenas uma verificação do arquivo e não promove dados à produção.

Uma recuperação que substitua o banco principal exige procedimento separado: identificar a cópia, salvar o estado atual e planejar a promoção. O restore de verificação não sobrescreve a demonstração.

## Provisionamento e configuração a partir do código

Esta seção documenta reprodução e alterações planejadas, não a reativação cotidiana.

- `scripts/terraform-plan.py bootstrap` produz o plano do bootstrap; `scripts/bootstrap.py` cria seus recursos e migra o estado ao GCS. Não reaplicar estado local antigo sobre o backend existente.
- Bootstrap em `todo/bootstrap` e automação em `todo/main` têm acessos distintos. `--migrate-only` retoma somente uma migração interrompida.
- **Infrastructure → plan** verifica exatamente duas e2-micro, três discos de 10 GiB e os firewalls previstos. A allowlist rejeita recursos adicionais e exclusões no fluxo normal.
- **Infrastructure → apply** exige `confirmation=PROVISION`. Após provisionar, configurar imediatamente os hosts por deploy ou desligar se a configuração não puder prosseguir.
- Ansible usa `site.yml` para configuração completa e `operations.yml` para scripts operacionais. Medir idempotência com os mesmos parâmetros e investigar alterações inesperadas.
- **Operate → acceptance** utiliza uma segunda imagem já transferida e valida isolamento, persistência, rollback, outage e recuperação. **recovery** retoma somente as verificações de recuperação pendentes. Ambos têm até 40min e encerram com parada.

Nenhum push aplica Terraform ou inicia VMs. Não executar operações de nuvem simultaneamente.

## Testes locais

Com Node.js 24, executar `npm ci`, `npm test` em backend e frontend e `npm run build` no frontend. Com Docker/Compose e Python 3, usar `scripts/integration.py` e `scripts/test-release.py`; ambos utilizam o projeto `todo-implementation` por padrão. Eles exercitam Mongo real, persistência, outage e rollback. Não apresentam esses resultados como execução GCP.

Para backup local, com o Compose disponível em Bash:

```bash
export COMPOSE_PROJECT_NAME=todo-implementation
export TODO_ROOT="$PWD/.local" COMPOSE_FILE="$PWD/docker-compose.yaml" MONGO_IMAGE=todo-mongo:local
bash scripts/backup.sh
```

No Git Bash/Windows, utilizar `COMPOSE_FILE="$(pwd -W)/docker-compose.yaml"` e `MSYS_NO_PATHCONV=1`. Volumes, credenciais e backups locais são privados; manter o mesmo nome de projeto Compose para reencontrar os dados.

## Lista da demonstração e ensaio

A lista é pública e compartilhada. Preparar intencionalmente dados fictícios pela interface, sem remover volumes. A inicialização não reinsere tarefas em um banco já inicializado. O [registro ACE-10](ensaio-alunos.md) deve ser preenchido pelos participantes após demonstrarem aplicação, diagnóstico e operações essenciais.

## Encerramento definitivo

O ambiente atual está preservado. **Decommission infrastructure** exige `DESTROY-TODO`, liga as VMs se necessário e valida backup final antes de remover VMs/discos/rede. Se o backup falhar, não deve destruir. Buckets/IAM/OIDC do bootstrap permanecem em módulo separado e podem manter cobrança de armazenamento/operações. A remoção desses dados exige planejamento próprio; não apagar estado para resolver lock.

## Recomendação de rotação do token DuckDNS

Recomenda-se substituir a credencial potencialmente exposta em uma captura anterior e atualizar as integrações da mesma conta em uma janela de manutenção. Essa recomendação não representa funcionalidade pendente e não será executada nesta finalização.

1. Identificar os clientes que usam o token atual e reservar uma janela de atualização.
2. Rotacionar a credencial na conta oficial DuckDNS.
3. Atualizar `DUCKDNS_TOKEN` em **Settings → Secrets and variables → Actions**, diretamente no campo protegido.
4. Atualizar os demais clientes e conferir a resolução DNS.
5. Na próxima janela de utilização, validar start/HTTPS e encerrar com stop.

Não incluir o valor em chat, histórico de comandos, documentação ou evidências.
