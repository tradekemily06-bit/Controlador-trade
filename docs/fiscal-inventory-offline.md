# Inventário fiscal offline (somente leitura)

O executor local não envia registros financeiros para o GitHub nem para o ChatGPT. Execute-o na máquina que contém o banco, usando uma **cópia protegida e fechada**. Preserve o original imutável e feche o aplicativo/qualquer processo que possa escrever no banco antes de copiar.

## Comando

A partir da raiz do repositório:

```powershell
python -m finance.fiscal_inventory_cli --database "D:\Caminho\Seguro\fiscal-copy.sqlite3" --output "D:\Relatorios\fiscal-inventory.json" --closed-copy-confirmed
```

O arquivo JSON contém:
- SHA-256 e tamanho do banco e dos sidecars SQLite `-wal` / `-shm`, quando presentes;
- tabelas, colunas, contagens e cardinalidade agregada de proprietários;
- achados de registros sem proprietário, múltiplos proprietários, revisões órfãs, relação incompleta e chave estrangeira composta ausente;
- contagem e SHA-256 determinístico da história de revisões, sem incluir seus conteúdos;
- confirmação de que os hashes dos arquivos permaneceram iguais durante a leitura;
- sequência offline e plano de rollback.

O comando abre o banco com URI SQLite `mode=ro` e `PRAGMA query_only=ON`. Se o banco ou qualquer sidecar mudar durante a leitura, o relatório é recusado. O relatório não contém IDs de proprietários, nomes de revisores, referências, valores, notas ou payloads.

## Limites

- O executor não migra, corrige, atribui proprietários, exporta linhas nem altera o banco.
- O SHA-256 da história de revisões é um fingerprint para comparação de integridade, não prova de propriedade ou autenticidade.
- A presença de um único proprietário em uma tabela também não prova quem é o titular legítimo.
- Nenhuma migração poderá avançar sem mapeamento explícito de titularidade, evidência independente, aprovação registrada, dry-run em outra cópia, backup verificável e rollback testado.
- A factory fiscal e as filas antigas permanecem desconectadas do Assistente enquanto a reconciliação não for aprovada. O bloqueio remoto fail-closed deve permanecer ativo.
