const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')

const pinned = Array.from({length:12}, (_, i) => 'chase' + (i+1))
const keys = ['popular', 'other', ...pinned.slice().reverse()]
const cards = keys.map(key => ({
  key, name:key, pin_order:pinned.indexOf(key)+1,
  heat:key === 'popular' ? 100 : key === 'other' ? 10 : 0,
  created_at:key === 'other' ? 10 : 0,
  params_type:{min_images:1, max_images:1, min_texts:0, max_texts:0, default_texts:[]}
}))
const context = {
  ref:value=>({value}), computed:getter=>({get value(){return getter()}}),
  onUnmounted:()=>{}, onThumbnailEvict:()=>()=>{}, setThumbnailWindow:()=>{},
  seedClientRecipes:()=>{}, yieldToUI:async()=>{}, getTemplatePreviewPath:async()=>'/preview.jpg',
  PAGINATION:{templatesPerPage:9}, CATEGORY_UI_TO_API:{all:'all',image:'image_only'},
  getCategories:async()=>({all:keys, image_only:keys, text_only:[], mixed:[], cards}),
  console
}
vm.runInNewContext(fs.readFileSync(path.join(__dirname,'../src/composables/useTemplateData.js'),'utf8')
  .replace(/^import .*$/gm,'').replace(/export /g,''),context)

async function verify(){
  const app = context.useTemplateData()
  await app.fetchMemeCategories()
  const page = () => Array.from(app.currentPageTemplates.value, card=>card.key)
  for (const category of ['all','image']){
    app.selectedCategory.value = category
    app.currentPage.value = 1
    assert.deepEqual(page(),pinned.slice(0,9))
    app.currentPage.value = 2
    assert.deepEqual(page(),[...pinned.slice(9),'popular','other'])
  }
  assert.deepEqual(Array.from(app.spotlight.value, card=>card.key),['popular','other'])
  app.currentPage.value = 1
  app.sortMode.value = 'new'
  assert.equal(page()[0],'other')
  console.log('PASS pinned public templates across pages, organic rankings and date sort')
}
verify().catch(error=>{console.error(error); process.exitCode=1})
