import test from 'node:test'
import assert from 'node:assert/strict'
import collect from '../scripts/cfbdepth_browserless.mjs'

const teams = [
  {slug:'alpha', spreadsheetId:'a', injuryReport:'101'},
  {slug:'bravo', spreadsheetId:'b', injuryReport:'101'},
]
const response = (path, status, payload) => ({
  status: () => status, url: () => 'https://cfbdepth.com' + path,
  ok: () => status === 200, json: async () => payload,
})
const sheet = (id,status,payload) => response('/team-pages/api/sheets/'+id+'/data?gid=101',status,payload)

function fixture(responses) {
  const visits = []
  return {
    visits,
    url: () => visits.at(-1),
    waitForResponse: async predicate => responses.find(predicate) || null,
    goto: async url => {
      visits.push(url)
      return response(new URL(url).pathname,200)
    },
    frames: () => [],
  }
}

test('only the matching page-loaded injury report is returned, without unrelated response fields',async()=>{
  const data = {success:true,rows:[{Col1:'Player Name'}],timestamp:7}
  const page = fixture([response('/team-pages/api/sheets/a/data?gid=777',200,{}),
    sheet('b',200,{...data,timestamp:9}),sheet('a',200,{...data,other:'unused'})])
  const result = await collect({page,context:{teams}})
  assert.deepEqual(page.visits,teams.map(t=>'https://cfbdepth.com/'+t.slug+'/injury-status'))
  assert.deepEqual(result.data.reports,[{slug:'alpha',status:200,payload:data},
    {slug:'bravo',status:200,payload:{...data,timestamp:9}}])
})

test('stop on rejected access or a provider cooldown before the next browser navigation', async()=>{
  for (const status of [401,403,429]) {
    const page = fixture([sheet('a',status)])
    const result=await collect({page,context:{teams}})
    assert.equal(page.visits.length,1)
    assert.deepEqual(result.data.reports,[{slug:'alpha',status}])
  }
})

test('HTML, access prompts and missing reports never mean an injury-free team', async()=>{
  for (const [responses,status] of [
    [[sheet('a',200,{success:false,error:'Automated data access is restricted.'})],403],
    [[sheet('a',200,'<html>not a report')],502],
    [[],0],
  ]) {
    const page=fixture(responses)
    const result=await collect({page,context:{teams:teams.slice(0,1)}})
    assert.deepEqual(result.data.reports,[{slug:'alpha',status}])
  }
})
