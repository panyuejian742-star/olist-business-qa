// All inputs are prepared by replay.py. Never open an existing database.
import { createRequire } from 'node:module'
import { readFileSync } from 'node:fs'
import { createHash } from 'node:crypto'
import assert from 'node:assert/strict'

const { PGlite } = createRequire(import.meta.url)('@electric-sql/pglite')
const {tables, links, queries} = JSON.parse(readFileSync(0, 'utf8'))
const db = new PGlite()
const receipt = {rows:{}, queries:{}}
const ident = name => {
  assert.match(name, /^[a-z][a-z0-9_]*$/)
  return '"' + name + '"'
}

try {
  receipt.database = (await db.query("show server_version")).rows[0].server_version
  await db.exec("CREATE ROLE review_reader NOLOGIN; SET work_mem = '32MB';")
  for (const [table, spec] of Object.entries(tables)) {
    const name = ident(table)
    const definitions = spec.columns.map(([column, type]) => {
      assert.match(type, /^(TEXT|INTEGER|TIMESTAMP|NUMERIC\(14,2\))$/)
      return ident(column) + ' ' + type
    })
    definitions.push('PRIMARY KEY (' + spec.key.map(ident).join(', ') + ')')
    const csv = readFileSync(spec.file)
    assert.equal(createHash('sha256').update(csv).digest('hex'), spec.sha256)
    await db.exec('CREATE TABLE public.'+name+' ('+definitions.join(', ')+')')
    await db.exec("COPY public."+name+" FROM '/dev/blob' WITH (FORMAT csv, HEADER MATCH, FORCE_NULL *)",
                  {blob: new Blob([csv])})
    const result = await db.query("SELECT count(*)::int AS n FROM public."+name)
    assert.equal(result.rows[0].n, spec.rows)
    receipt.rows[table] = result.rows[0].n
  }
  for (const [from, column, to, key] of links) {
    await db.exec('ALTER TABLE public.'+ident(from)+' ADD FOREIGN KEY ('+ident(column)
      +') REFERENCES public.'+ident(to)+' ('+ident(key)+')')
  }
  await db.exec('ANALYZE')
  const path = new URL('../../v21/SQLBot/tools/business_profiles/olist_views.sql', import.meta.url)
  await db.exec(readFileSync(path, 'utf8'))
  await db.exec("BEGIN READ ONLY; SET LOCAL ROLE review_reader; SET LOCAL statement_timeout='30s'")
  for (const [key, query] of Object.entries(queries)) {
    const result = await db.query(query, [], {rowMode:'array'})
    receipt.queries[key] = result.rows
  }
  await db.exec("ROLLBACK")
  console.log(JSON.stringify(receipt))
} catch (error) {
  // Never print failing input records or an entire CSV on a COPY failure.
  console.error(error.code ?? "validation error", error.message.slice(0, 250))
  process.exitCode = 1
} finally {
  await db.close()
}
