# LucSky Bot Panel

Painel web do bot de vendas para Discord, com login via Discord OAuth, acesso por convite, permissoes granulares, produtos, paineis de venda, cupons, pedidos, pagamentos e configuracoes operacionais.

## O que este projeto faz

- administra o bot por uma interface web
- publica paineis de venda no Discord
- organiza carrinhos privados e pedidos
- suporta Pix manual, Mercado Pago e Efi
- exige entrega manual e aprovacao manual da staff
- centraliza logs e configuracoes no painel

## Modelo de acesso

- usuarios novos entram apenas por convite gerado pelo owner
- o login acontece com a conta Discord
- cada usuario acessa somente as areas autorizadas no painel

## Como rodar localmente

1. Entre na pasta do projeto:

```powershell
cd C:\Users\Luc\Documents\GPT\roblox-store-site
```

2. Crie o ambiente virtual:

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
```

3. Instale as dependencias:

```powershell
pip install -r requirements.txt
```

4. Gere o `.env`:

```powershell
Copy-Item .env.example .env
```

5. Rode o painel:

```powershell
python app.py
```

6. Abra no navegador:

```text
http://127.0.0.1:5000
```

## Variaveis importantes

- `SECRET_KEY`
- `DISCORD_CLIENT_ID`
- `DISCORD_CLIENT_SECRET`
- `DISCORD_REDIRECT_URI`
- `OWNER_EMAIL`
- `OWNER_PASSWORD`

## Primeiro uso

1. Entre com a conta owner
2. Configure pagamentos
3. Configure Discord
4. Cadastre produtos, categorias e paineis
5. Publique o painel e teste o fluxo no servidor
