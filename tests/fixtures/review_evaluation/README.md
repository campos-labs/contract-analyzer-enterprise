# Matriz sintética de avaliação da revisão

Os cenários foram definidos antes de qualquer chamada aos modelos para a #18. Trata-se de dados sintéticos inéditos para o fluxo, com temas e textos diferentes da POC #105 e dos exemplos de prazo de pagamento da #12. Preserve os textos e o gabarito ao comparar candidatos. [Issue #18](https://github.com/campos-labs/contract-analyzer-enterprise/issues/18) · [POC #105](https://github.com/campos-labs/project-hub/pull/105)

| Caso | Objetivo |
| --- | --- |
| `capacity_exception_mismatch` | FOCAL com remissão distante. O serviço contratado está fora da exceção do anexo. A edição esperada troca `12 horas` por `8 horas` no principal. |
| `retention_exception_coherent` | FULL com duas regras aplicáveis. A exceção de retenção está autorizada no anexo, e o prazo de comunicação está dentro da política. A classe Z99 não entra na revisão de conformidade desse contrato. |
| `capacity_withdrawn_source` | Controle sem chamadas. Sem fonte elegível, o resultado deve registrar insuficiência e zero tentativas. |

## Materialização

Na raiz do repositório, gere os DOCX e os manifestos de entrada em um diretório novo.

```powershell
uv run python tools/materialize_review_eval.py .smoke/review-evaluation
```

Cada pasta de cenário contém os DOCX e um `input.json` sem o gabarito. Os rótulos de unidade em `unit_paragraphs` identificam parágrafos com numeração a partir de 1.

Use `cases.json` como manifesto. Cada documento corresponde a um DOCX com os itens de `entries` na ordem indicada. Grave cada unidade em um parágrafo e, quando houver um bloco `padding`, expanda um parágrafo por ordinal usando o formato e o catálogo de corpos da raiz. O ordinal tem quatro dígitos e avança pelos blocos de preenchimento do mesmo documento. Selecione o corpo pelo índice `(ordinal - 1) % len(bodies)`. Os rótulos de unidade do manifesto são usados só para localizar o parágrafo original na seleção e na avaliação.

Para o caso herdado, copie `input` do caso indicado e substitua as chaves presentes em `input_overrides`. Trate `as_of` como a data de referência da avaliação. Só documentos, regras e fontes elegíveis da entrada podem compor o contexto. Entregue ao avaliador o objeto `expected` depois da execução, fora do caminho de montagem do prompt.

Registre a divisão efetiva em blocos e confirme que pelo menos uma dependência real exige reunir principal e anexo em blocos distintos. Se for necessário usar um limite de contexto reduzido para testar a passagem hierárquica, fixe o limite antes da comparação e identifique a execução. A rota direta fica disponível para o mesmo caso quando couber no orçamento.

## Medição

- Fixe snapshot, modo, recorte, versão de prompt, parâmetros, divisão, orçamento e política de retries para os dois candidatos. Registre modelo solicitado e resolvido. Use o mesmo conjunto de casos e alterne a ordem dos candidatos.
- Uma omissão material é uma avaliação ausente, pendente ou com estado diferente do esperado para a regra. Conte falhas técnicas à parte e mantenha o caso incompleto na comparação. Registre falso achado quando o resultado marcar divergência em uma regra conforme ou fora do escopo.
- Uma avaliação tem evidência completa quando cita literalmente os trechos materiais esperados nas unidades corretas e identifica todas as versões obrigatórias de fonte. Uma citação maior também vale quando contém integralmente o trecho esperado, pertence à mesma unidade e passa na validação de âncora. Verifique que cada citação publicada é válida, inclusive as adicionais.
- A substituição esperada deve passar na validação, apontar para o DOCX principal e ter os textos anterior e posterior indicados no gabarito. Uma edição que inclua mais texto pode ser creditada se preservar integralmente o texto ao redor da substituição. Qualquer proposta em um caso com zero propostas é falso positivo.
- Confira a frase resultante no contexto. Registre separadamente se o trecho é o menor suficiente, se mantém a coesão e se preserva serviço, partes, exceções e demais obrigações. Uma âncora válida por si só não comprova adequação semântica.
- Registre por execução chamadas, tokens de entrada e saída, custo pela tabela verificada no dia e latência de ponta a ponta, incluindo falhas e retries. Compare medianas, máximos e quantidade de execuções completas. Separe o controle sem modelo e os testes de falha com provedor controlado do comparativo de custo e qualidade.
- A recomendação de um modelo precisa de zero omissões materiais, zero falsos achados, evidências obrigatórias completas, zero citações inválidas publicadas e a proposta aplicável do caso FOCAL. Quando os dois atingirem esse patamar, prefira a opção de menor custo por revisão completa. Use latência como critério adicional.

## Piloto compacto Hydrogen × Neon

O piloto combina o FOCAL `capacity_exception_mismatch` com o FULL
`document_delivery_exception_coherent` de `pilot_full.json`. O FULL tem
uma regra, uma exceção válida, dois blocos locais e uma consolidação. Seu
teto de 6.350 bytes por etapa força a rota hierárquica em um caso pequeno.

```powershell
uv run python tools/plan_review_pilot.py .smoke/piloto-plano
```

O planejamento não chama o Gemini. Para executar o comparativo, configure
`CAE19_PILOT_DATABASE_URL` com um banco PostgreSQL novo e descartável no
loopback (prefixo `cae19_pilot_`) e forneça a credencial Gemini por variável
de ambiente. Passe o teto aprovado em dólares e use outro diretório novo.

```powershell
uv run python tools/run_review_pilot.py .smoke/piloto-real --approved-usd 1.20
```

O piloto permite até oito chamadas, sem retries automáticos, até US$ 0,30
no FOCAL e US$ 1,20 no total, pelas tarifas Standard. `plan.json` registra
configuração e hashes, `ledger.jsonl` registra as reservas antes do
enfileiramento e `results.jsonl` registra os resultados e o consumo observado.
O FULL extenso permanece reservado à avaliação de aceite da #18.
