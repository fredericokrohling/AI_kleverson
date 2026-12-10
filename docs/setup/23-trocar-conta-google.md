# 23. Trocar a conta Google lida pelo assistente

**Quando usar:** a conta que o assistente lê precisa mudar. O caso que motivou este guia:
`fredericok@gmail.com` foi usada no desenvolvimento e sai; `fsumail360@gmail.com` entra.

**O que muda:**

- **Nenhuma permissão nova** no Google e **nenhuma mudança no `.env`**: o app OAuth, o ID
  do cliente e a chave secreta continuam os mesmos.
- **Um comando novo:** `apagar-conta-google`, que primeiro só conta o que veio da conta
  antiga e só apaga com `--executar` e o e-mail digitado de novo.

Tempo estimado: 40 minutos (a maior parte é o backup e a conferência).

## Por que a troca tem uma ordem

Cada Empresa tem **uma única conta Google** (premissa de isolamento, guia 13). Por isso o
console recusa conectar a conta nova na Empresa enquanto a antiga estiver lá. A ordem é:

1. backup;
2. tirar da agenda antiga os eventos que o assistente criou (enquanto ainda há acesso);
3. levantamento do que será apagado (não muda nada);
4. apagar (o comando também desliga a conta antiga da Empresa);
5. conectar a conta nova;
6. revogar o acesso do app na conta antiga.

O passo 2 vem antes do 4 porque, depois de apagar, o assistente perde o token da conta
antiga e não consegue mais mexer na agenda dela.

## 23.1 Confirmar qual conta é lida hoje

**Por quê:** a conta não fica no `.env`. Ela é gravada na tabela `oauth_tokens` no momento
do login (uma linha por conta, com a Empresa dela e o token criptografado). O `.env` guarda
só a identidade do **app** (ID do cliente e chave secreta), que serve para qualquer conta.

1. No console: **Configurações → Contas conectadas** mostra cada Empresa e a sua conta.
2. Ou no servidor:

```bash
cd ~/AI_kleverson
docker compose exec db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "
  SELECT t.account_email, c.id AS empresa_id, c.name AS empresa, t.updated_at
  FROM oauth_tokens t JOIN companies c ON c.id = t.company_id;"'
```

## 23.2 Google Cloud e conta nova

**Por quê:** o projeto do Google Cloud é a identidade do app, não a conta lida. Ele pode
continuar no projeto `assistente-pm` mesmo que tenha sido criado com a conta antiga. Mas
se a conta antiga for desativada um dia, o projeto vai junto. Por isso a conta nova vira
**proprietária** do projeto.

Entre em console.cloud.google.com **com a conta antiga** e escolha o projeto `assistente-pm`.

1. **IAM e administrador → IAM → Permitir acesso**: principal `fsumail360@gmail.com`,
   papel **Proprietário**. A conta nova recebe um convite por e-mail: abra-o e aceite.
2. Saia e entre de novo no Google Cloud **com a conta nova**. Confira que o projeto aparece.
3. **Google Auth Platform → Público**:
   - Se o status for **Em produção**: nada a fazer. Qualquer conta Google pode entrar (o
     aviso de app não verificado continua, é esperado).
   - Se o status for **Teste**: em **Usuários de teste**, adicione `fsumail360@gmail.com`.
     Sem isso, o Google recusa o login com "acesso bloqueado". Lembre que, em Teste, o
     login expira a cada 7 dias (por isso o guia 02 pede **Publicar app**).
4. **Google Auth Platform → Branding**: troque o **e-mail de suporte** e o **contato do
   desenvolvedor** para `fsumail360@gmail.com` (o Google só oferece contas que são
   proprietárias do projeto, por isso o passo 1 vem antes). Domínios autorizados não mudam.
5. **Acesso a dados**: confira que os escopos continuam só estes cinco, sem nenhum de escrita
   no Gmail: `openid`, `userinfo.email`, `gmail.readonly`, `calendar.events`, `drive.readonly`.
6. **APIs e serviços → Biblioteca**: Gmail API, Google Calendar API e Google Drive API
   continuam ativadas (são do projeto, não da conta).
7. **Clientes**: o URI de redirecionamento continua
   `https://assistente.<sua-rede>.ts.net/auth/google/callback`. Nada muda no `.env`.

**Na conta nova (`fsumail360@gmail.com`):**

- **Agenda:** o assistente descobre as reuniões e a Empresa de cada reunião ao vivo pela
  agenda da conta conectada. Os convites das reuniões precisam chegar a essa conta (ou a
  agenda de onde eles chegam precisa ser compartilhada com ela).
- **Drive:** as pastas monitoradas precisam ser da conta nova ou compartilhadas com ela. As
  pastas cadastradas para a conta antiga são apagadas no passo 23.5; cadastre de novo em
  **Cadastros → Pastas do Drive**.
- **Pastas (rótulos) do Gmail ligadas a projetos:** os rótulos são de cada caixa de e-mail.
  Crie os rótulos na conta nova e ligue de novo a cada projeto em **Cadastros → Projetos**.

## 23.3 Backup

**Por quê:** apagar é irreversível. O backup é a única volta. São dois: o banco e a pasta de
arquivos originais (e-mails `.eml`, anexos, versões do Drive, transcrições importadas).

```bash
cd ~/AI_kleverson
mkdir -p ~/backups
# Para o coletor: nada novo entra enquanto você confere e apaga.
docker compose stop coletor
# Banco inteiro, no formato do pg_dump que o pg_restore lê (-Fc).
docker compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' \
  > ~/backups/banco-antes-troca-conta-$(date +%F).dump
# Pasta de arquivos, compactada (o contêiner do coletor enxerga o volume em /dados).
docker compose run --rm --no-deps -v ~/backups:/backup coletor \
  tar czf /backup/arquivos-antes-troca-conta-$(date +%F).tgz -C /dados .
# Confere que os dois arquivos existem e não estão vazios.
ls -lh ~/backups
```

Para ter uma terceira cópia fora do servidor, tire também um **snapshot manual** da
instância no Lightsail (**Snapshots → Create snapshot**).

## 23.4 Tirar da agenda antiga os eventos criados pelo assistente

**Por quê:** os prazos postos com **Pôr na agenda** estão na agenda Google da conta antiga.
O comando abaixo apaga lá só os eventos com a marca invisível do assistente; nenhum outro
evento é tocado. Troque `1` pelo id da Empresa visto em 23.1.

```bash
docker compose run --rm --no-deps coletor python -m app.cli apagar-eventos-criados --empresa 1
```

Se preferir manter esses eventos na agenda antiga, pule este passo.

## 23.5 Levantamento e exclusão

**Por quê o levantamento:** você vê o número exato de cada coisa antes de decidir. O
comando sem `--executar` não muda nada.

```bash
docker compose run --rm --no-deps coletor python -m app.cli apagar-conta-google \
  --conta fredericok@gmail.com --escopo conta
```

Escopos:

| Escopo | Apaga | Fica |
| --- | --- | --- |
| `conta` (padrão) | e-mails e anexos, versões do Drive, reuniões vindas da agenda, e tudo o que foi calculado deles: classificações, fatos, alertas, rascunhos, dispensas de Para responder, tags nos itens, briefings, registros de Na agenda, pastas e arquivos do Drive, rótulos do Gmail ligados a tags, rodadas de coleta, o token da conta | transcrições (extensão e importadas) e as falas delas; cadastros |
| `empresa` | tudo do escopo `conta` **e** as transcrições, as reuniões ao vivo e os trechos ao vivo | cadastros |

Nos dois escopos ficam: a Empresa, projetos, pessoas, tags, regras de alerta, o histórico de
gasto do Claude (é a base do teto de US$ 10 do mês) e o log de auditoria.

Arquivos do disco: saem só os que nenhum outro item usa (o mesmo PDF pode estar num e-mail
de outra Empresa).

Para apagar de fato, repita com `--executar` e o e-mail de novo em `--confirmo`:

```bash
docker compose run --rm --no-deps coletor python -m app.cli apagar-conta-google \
  --conta fredericok@gmail.com --escopo conta \
  --executar --confirmo fredericok@gmail.com
```

Tudo é apagado numa transação só: se algo falhar, nada é apagado. O que foi apagado fica
registrado no log de auditoria (página Processamento), com as contagens.

## 23.6 Conectar a conta nova

```bash
# Volta a ligar o coletor.
docker compose start coletor
```

1. No console, **Configurações → Contas conectadas**. Escolha a Empresa e clique em
   **Conectar conta Google**.
2. Na tela do Google, escolha **fsumail360@gmail.com** (o console sempre pergunta a conta).
3. "O Google não verificou este app": **Avançado → Acessar** (esperado, o app é seu).
4. Marque **todas** as permissões. Se faltar alguma, o console avisa qual.
5. Teste no servidor:

```bash
docker compose run --rm --no-deps coletor python -m app.cli testar-google
```

**Coleta sem histórico:** a conta nova começa a ser lida a partir de agora, como na primeira
instalação. Se quiser trazer um período anterior:
`docker compose run --rm --no-deps coletor python -m app.cli coletar-gmail --desde AAAA-MM-DD`.

Se quiser, renomeie a Empresa "Teste aplicacao" em **Cadastros**.

## 23.7 Revogar o acesso na conta antiga

Entre em myaccount.google.com/permissions **com a conta antiga**, abra o app e clique em
**Remover acesso**. O token antigo já foi apagado do banco, mas revogar garante que ele não
vale mais nem se alguém tivesse uma cópia (por exemplo, num backup).

## Se precisar voltar atrás

```bash
docker compose stop app coletor
docker compose exec -T db sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists' \
  < ~/backups/banco-antes-troca-conta-AAAA-MM-DD.dump
docker compose run --rm --no-deps -v ~/backups:/backup coletor \
  tar xzf /backup/arquivos-antes-troca-conta-AAAA-MM-DD.tgz -C /dados
docker compose start app coletor
```

Depois de voltar, conecte de novo a conta antiga se quiser lê-la (o token restaurado pode
ter sido revogado no passo 23.7).
