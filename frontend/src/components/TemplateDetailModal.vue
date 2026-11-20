<template>
  <view v-if="show" class="template-detail-modal" @touchmove.stop>
    <view class="detail-content">
      <view class="sheet-grip"/>
      <view class="detail-header"><view class="heading-copy"><text class="ui-kicker">YOUR PRIVATE MEME LAB</text><text class="detail-title">{{detail?.name || '制作表情包'}}</text></view><button class="favorite-corner" :class="{saved:favorite}" :aria-label="favorite?'取消收藏':'收藏模板'" @click="$emit('favorite')">{{favorite?'♥':'♡'}}</button><button class="ui-close" aria-label="关闭制作" @click="$emit('close')">×</button></view>
      <scroll-view scroll-y class="detail-body" :style="{height:bodyHeight+'px'}" :show-scrollbar="false">
        <view class="body-inner">
          <view class="template-summary"><image v-if="detail?.previewImage" :src="detail.previewImage" mode="aspectFit" class="example-image"/><view v-else class="example-pending">☺</view><view class="summary-copy"><text class="summary-title">套个模板，一键造梗</text><text class="summary-hint">图片 {{detail?.imageCount || '0-0'}} 张 · 文字 {{detail?.textCount || '0-0'}} 段</text><text class="summary-caption">{{detail?.inputHint || '换照片、改文字，马上变你的梗'}}</text></view></view>
          <button class="example-share" :loading="exampleSharing" :disabled="exampleSharing" @click="$emit('shareExample')"><text class="example-share-icon">↗</text><view><text>分享这张示例</text><text class="example-share-hint">喜欢原图？直接发给朋友</text></view></button>
          <view v-if="detail?.creator?.name" class="creator-credit"><image v-if="detail.creator.avatar" :src="'data:image/jpeg;base64,'+detail.creator.avatar"/><text>造梗人 · {{detail.creator.name}}</text></view>
          <view v-if="imageInputCount>0" class="image-input-section">
            <view class="section-heading"><text class="detail-label">添加图片</text><text class="step-tag">{{templateImages.length}} / {{imageInputCount}}</text></view>
            <button v-if="!templateImages.length" class="image-upload-area" @click="$emit('chooseImages')"><view class="upload-icon">＋</view><text class="upload-title">选一张喜欢的照片</text><text class="upload-text">{{imageUploadText}}</text></button>
            <view v-else class="photo-card"><view class="photo-toolbar"><text>图片 {{activeImageIndex+1}}</text><button class="remove-image-btn" aria-label="移除当前图片" @click="$emit('removeImage',activeImageIndex)">移除 ×</button></view><image :src="templateImages[activeImageIndex] || templateImages[0]" class="uploaded-photo" mode="aspectFit" @click="$emit('editImage',activeImageIndex)"/><button class="edit-photo-btn" @click="$emit('editImage',activeImageIndex)"><text>⌗ 编辑这张图片</text><text class="edit-tools">选主角 · 翻转 · 去背景 ›</text></button></view>
            <scroll-view v-if="templateImages.length>1" scroll-x class="template-images-strip"><view class="template-images-grid"><button v-for="(image,index) in templateImages" :key="index" class="template-image-item" :class="{chosen:index===activeImageIndex}" :aria-label="'编辑图片'+(index+1)" @click="$emit('editImage',index)"><image :src="image" class="template-image" mode="aspectFill"/><text>{{index+1}}</text></button></view></scroll-view>
            <button v-if="templateImages.length && templateImages.length<imageInputCount" class="add-images-btn" @click="$emit('chooseImages')">＋ {{imageUploadText}}</button>
            <text class="editing-note">原图会保留，修改后也能随时还原。</text>
          </view>
          <view v-if="detail?.faceBlend && fusionExperiments" class="blend-section">
            <text class="detail-label">像素融合试验</text>
            <text class="editing-note">效果待验收：这些算法不能迁移原主体的表情。</text>
            <view class="blend-options"><button v-for="option in blendOptions" :key="option.value" :class="{chosen:faceBlend===option.value}" @click="$emit('blend',option.value)">{{option.label}}</button></view>
            <text class="editing-note">{{faceBlend==='expression'?'试验效果：混合原五官、优先保留原表情，可能出现重影。':'先在编辑中框选五官，避开衣服和背景；动作与道具由模板保留。'}}{{faceBlend==='seamless'?' 无缝融合会适配原图明暗，肤色可能变化。':''}}</text>
          </view>
          <view v-if="textMax>0" class="text-input-section"><view class="section-heading"><text class="detail-label">写点什么</text><text class="step-tag">{{textRange.min===textRange.max ? textRange.max+'段文字' : textRange.min+'–'+textRange.max+'段'}}</text></view><view v-for="(val,idx) in textInputs" :key="idx" class="text-input-item"><view class="field-row"><text>文字 {{idx+1}} · {{idx<textRange.min?'必填':'可选'}}</text><text>{{(val||'').length}} / {{getTextMaxLength(idx)}}</text></view><textarea class="text-input" auto-height :show-confirm-bar="false" :placeholder="getTextPlaceholder(idx)" v-model="textInputs[idx]" :maxlength="getTextMaxLength(idx)" :cursor-spacing="100"/></view></view>
          <button class="more-info" @click="moreInfo=!moreInfo">模板说明与素材来源 <text>{{moreInfo?'−':'＋'}}</text></button>
          <view v-if="moreInfo" class="template-info-section">
            <text>关键词：{{displayKeywords.join('、') || '无'}}</text>
            <text>标签：{{(detail?.tags||[]).join('、') || '无'}}</text>
            <text v-if="detail?.defaultTexts?.length">默认文字：{{detail.defaultTexts.join('、')}}</text>
            <text v-if="detail?.localCapable">支持本机快制，不兼容时自动使用云端合成。</text>
            <view v-if="detail?.attribution?.source_url" class="source-credit"><text>来源：{{detail.attribution.author || '原作者'}} · {{detail.attribution.license}}</text><text selectable class="source-url">{{detail.attribution.source_url}}</text></view>
            <view v-if="detail?.key" class="template-report"><report-template :template-key="detail.key"/></view>
          </view>
        </view>
      </scroll-view>
      <view class="detail-actions"><text class="action-hint">{{inputHint}}</text><button class="ui-primary" :disabled="!canGenerate" @click="$emit('generate')">一键生成损图 <text>✦</text></button></view>
    </view>
    <image-editor v-if="editorOpen && templateImages[activeImageIndex]" :src="templateImages[activeImageIndex]" :images="templateImages" :active-index="activeImageIndex" :busy="editorBusy" :error="editorError" :can-undo="editorCanUndo" @close="$emit('closeEditor')" @select="$emit('editImage',$event)" @edit="$emit('applyEdit',$event)" @undo="$emit('undoEdit')" @restore="$emit('restoreImage')"/>
  </view>
</template>
<script>
import ImageEditor from '@/components/TemplateImageEditor.vue'
import ReportTemplate from '@/components/ReportTemplate.vue'
const keywordLabels = new Map([['ai cat', '合成猫咪'], ['cat ai', '合成猫咪'], ['ai', '合成图像']])

export default {
  name: 'TemplateDetailModal',
  data:()=>({moreInfo:false,blendOptions:[{value:'color',label:'自然融合'},{value:'seamless',label:'无缝融合'},{value:'expression',label:'原表情优先'},{value:'replace',label:'原图替换'}]}),
  computed:{
    displayKeywords() {
      const words = this.detail?.keywords || []
      return [...new Set(words.map(word => keywordLabels.get(word.toLowerCase()) || word))]
    },
    bodyHeight(){const win=uni.getWindowInfo?.()||uni.getSystemInfoSync();return Math.max(120,Math.min(win.windowHeight-330,140+(this.imageInputCount?280:0)+this.textInputs.length*105+(this.moreInfo?160:50)))},inputHint(){if(this.editorBusy)return '图片处理中，请稍等一下';const min=Number(String(this.detail?.imageCount||'0-0').split('-')[0]);if(this.templateImages.length<min)return `再添加 ${min-this.templateImages.length} 张图片就好`;const filled=this.textInputs.filter(t=>String(t||'').trim()).length;if(filled<this.textRange.min)return `还需要 ${this.textRange.min-filled} 段文字`;return '准备好了，让表情出场吧'}},
  components: { ImageEditor, ReportTemplate },
  props: {
    show: { type: Boolean, required: true },
    detail: { type: Object, default: null },
    templateImages: { type: Array, default: () => [] },
    textInputs: { type: Array, default: () => [] },
    imageInputCount: { type: Number, default: 0 },
    imageUploadText: { type: String, default: '' },
    textRange: { type: Object, default: () => ({ min: 0, max: 0 }) },
    textMax: { type: Number, default: 0 },
    getTextPlaceholder: { type: Function, required: true },
    getTextMaxLength: { type: Function, required: true },
    canGenerate: { type: Boolean, default: false },
    favorite: { type: Boolean, default: false },
    activeImageIndex: { type:Number, default:0 },
    faceBlend:{type:String,default:'replace'}, fusionExperiments:Boolean,
    exampleSharing:Boolean,
    editorOpen:Boolean, editorBusy:Boolean, editorError:String, editorCanUndo:Boolean,
  },
  emits: ['shareExample', 'blend', 'close', 'chooseImages', 'removeImage', 'generate', 'favorite', 'editImage', 'closeEditor', 'applyEdit', 'undoEdit', 'restoreImage']
}
</script>


<style scoped>
.example-share{display:flex;align-items:center;justify-content:center;gap:16rpx;width:100%;padding:16rpx 22rpx;margin:-8rpx 0 26rpx;border:2rpx solid #ead3bb;border-radius:22rpx;background:#fff3e4;color:var(--accent-dark);font-size:25rpx;line-height:1.5;box-shadow:0 4rpx 0 #eddfcc}.example-share view{text-align:left}.example-share-icon{font-size:34rpx}.example-share-hint{display:block;font-size:20rpx;font-weight:400;color:#a18b74}.example-share[disabled]{opacity:.65}

.blend-section{margin-bottom:28rpx}.blend-options{display:flex;flex-wrap:wrap;gap:12rpx;margin:16rpx 0}.blend-options button{font-size:22rpx;padding:14rpx 18rpx;background:#fff;border:2rpx solid #e6dfd4;border-radius:16rpx}.blend-options button.chosen{border-color:#bb795b;background:#fff0e5;color:#985d40}
.template-detail-modal{position:fixed;inset:0;z-index:2000;background:rgba(29,43,47,.42);display:flex;align-items:flex-end;justify-content:center}.detail-content{width:100%;max-width:820rpx;height:calc(100% - 40rpx - env(safe-area-inset-top));max-height:94vh;background:var(--paper);border-radius:40rpx 40rpx 0 0;display:flex;flex-direction:column;overflow:hidden;animation:ui-sheet .24s ease-out}.sheet-grip{width:64rpx;height:7rpx;border-radius:7rpx;background:#ded9cf;margin:15rpx auto 4rpx;flex-shrink:0}.detail-header{display:flex;align-items:center;gap:12rpx;padding:16rpx 28rpx 22rpx;flex-shrink:0}.heading-copy{flex:1;min-width:0}.detail-title{display:block;font-size:34rpx;font-weight:750;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;margin-top:5rpx}.favorite-corner{width:80rpx;height:80rpx;display:flex;align-items:center;justify-content:center;border-radius:50%;background:#ffede2;color:#c88061;font-size:38rpx;padding:0;flex-shrink:0}.favorite-corner.saved{color:var(--accent-dark)}.detail-body{flex:1;height:0;min-height:0}.body-inner{padding:0 28rpx 24rpx}.template-summary{display:flex;gap:22rpx;padding:20rpx;background:#f2f0e8;border-radius:26rpx;margin:4rpx 0 28rpx}.example-image,.example-pending{width:128rpx;height:128rpx;background:#fff;border-radius:18rpx;flex-shrink:0}.example-pending{display:flex;align-items:center;justify-content:center;font-size:60rpx;color:#bda77b}.summary-copy{display:flex;flex-direction:column;justify-content:center;gap:7rpx;min-width:0}.summary-title{font-weight:650;font-size:26rpx}.summary-hint{font-size:23rpx;color:#687878}.summary-caption{font-size:21rpx;color:#8b938b}.section-heading{display:flex;align-items:center;justify-content:space-between;margin-bottom:16rpx}.detail-label{font-size:29rpx;font-weight:700}.step-tag{font-size:23rpx;color:#849088}.image-input-section,.text-input-section{margin-bottom:28rpx}.image-upload-area{width:100%;min-height:250rpx;background:#fff;border:2rpx dashed #e2d6c8;border-radius:28rpx;padding:28rpx 24rpx;display:flex;align-items:center;justify-content:center;flex-direction:column;gap:12rpx;line-height:1.5}.upload-icon{width:64rpx;height:64rpx;border-radius:22rpx;background:var(--peach);font-size:38rpx;color:var(--accent-dark)}.upload-title{font-size:27rpx;font-weight:600;color:var(--ink)}.upload-text{font-size:22rpx;color:#8c938a}.photo-card{background:#fff;border:2rpx solid var(--line);border-radius:26rpx;overflow:hidden}.photo-toolbar{display:flex;align-items:center;justify-content:space-between;padding:0 16rpx 0 22rpx;font-size:23rpx;color:#78847e}.remove-image-btn{font-size:23rpx;color:#b65e4e;padding:16rpx 12rpx;min-height:76rpx;line-height:1.6}.uploaded-photo{width:100%;height:280rpx;background:#f4f2ed}.edit-photo-btn{width:100%;min-height:80rpx;padding:18rpx 20rpx;display:flex;align-items:center;justify-content:space-between;gap:12rpx;font-size:25rpx;color:var(--accent-dark);line-height:1.5;background:#fff4ea}.edit-tools{font-size:21rpx;color:#947f6e}.template-images-strip{white-space:nowrap;margin-top:14rpx}.template-images-grid{display:flex;gap:12rpx;padding:4rpx}.template-image-item{width:100rpx;height:100rpx;border:3rpx solid transparent;border-radius:20rpx;position:relative;padding:0;overflow:hidden;flex-shrink:0}.template-image-item.chosen{border-color:var(--accent)}.template-image{width:100%;height:100%}.template-image-item text{position:absolute;bottom:0;left:0;background:#2f474b;color:#fff;font-size:20rpx;padding:0 10rpx;border-radius:0 10rpx 0 0}.editing-note{display:block;font-size:22rpx;color:#8b938c;margin-top:13rpx}.add-images-btn{font-size:24rpx;color:var(--accent-dark);background:var(--peach);padding:16rpx;margin-top:14rpx;border-radius:20rpx;line-height:1.6}.text-input-item{background:#fff;border:2rpx solid var(--line);border-radius:24rpx;padding:18rpx 22rpx;margin-bottom:14rpx}.field-row{display:flex;justify-content:space-between;gap:10rpx;font-size:21rpx;color:#89938b;margin-bottom:12rpx}.text-input{width:100%;min-height:64rpx;max-height:180rpx;line-height:1.6;font-size:28rpx;color:var(--ink)}.more-info{width:100%;display:flex;justify-content:space-between;font-size:23rpx;color:#7b8984;padding:18rpx 4rpx;line-height:1.5}.template-info-section{font-size:23rpx;color:#7b8984;line-height:1.8;padding:10rpx 4rpx 20rpx}.template-info-section text{display:block}.template-report{margin-top:18rpx;padding-top:4rpx;border-top:2rpx solid var(--line)}.source-credit{margin-top:12rpx}.source-url{word-break:break-all;font-size:21rpx}.detail-actions{flex-shrink:0;background:#fffdfa;border-top:2rpx solid var(--line);padding:14rpx 28rpx calc(22rpx + env(safe-area-inset-bottom))}.action-hint{display:block;text-align:center;color:#889085;font-size:22rpx;margin-bottom:10rpx}.detail-actions .ui-primary{gap:16rpx}
@media(max-width:350px){.edit-tools{font-size:19rpx}.detail-header{gap:8rpx}.ui-close,.favorite-corner{width:72rpx;height:72rpx}}
.detail-content{border:3rpx solid #fff;box-shadow:0 -10rpx 35rpx rgba(57,40,90,.12);background:var(--paper)}.template-summary{background:linear-gradient(125deg,#fbf4eb,#faf2e8);border:2rpx solid white;box-shadow:0 5rpx 0 #efe5d9}.example-image{border:3rpx solid white;box-shadow:0 5rpx 0 #e7d9ca;transform:rotate(-5deg)}.detail-actions{background:#fefefd;border-top:2rpx solid #f4ede5;padding-bottom:calc(28rpx + env(safe-area-inset-bottom))}.photo-card{border-color:#f0e8df;box-shadow:0 5rpx 0 #f3ece4}.edit-photo-btn{background:#f7f1ea;color:#9d9082}.edit-tools{color:#b3aa9f}.image-upload-area{border-color:#e7dacb;background:#fcf7f1}.upload-icon{background:linear-gradient(140deg,#ecc4b6,#cb9582);color:white;box-shadow:0 5rpx 0 #b9755c,inset 0 2rpx 0 #f8ecde}.text-input{background:white;border-color:#efe7de;box-shadow:inset 0 3rpx 0 #fcf8f3}.summary-title{color:#847667}.summary-hint,.summary-caption,.editing-note,.field-row{color:#aea499}
.template-summary{animation:ui-enter .35s ease-out both}.image-upload-area{animation:ui-enter .4s ease-out .06s both}.image-upload-area .upload-icon{animation:upload-invite 1.4s ease-in-out 2}.photo-card{animation:ui-reveal .25s ease-out both}.text-input-item{animation:ui-enter .35s ease-out .1s both}.favorite-corner.saved{animation:ui-pop .4s ease-out both}.text-input:focus{border-color:#e3aa87}.detail-actions{animation:ui-enter .3s ease-out both}@keyframes upload-invite{0%,100%{transform:translateY(0) rotate(0)}50%{transform:translateY(-6rpx) rotate(6deg)}}

.detail-content{height:auto;max-height:calc(100vh - 110px)}.detail-body{flex:initial;height:auto;max-height:calc(100vh - 350px)}.detail-header{padding-top:24rpx}.detail-header .ui-close,.favorite-corner{width:68rpx;height:68rpx;min-height:68rpx;font-size:34rpx}.summary-title{color:var(--ink)}.summary-hint,.summary-caption,.field-row{color:#8c8b7d}
.creator-credit{display:flex;align-items:center;gap:12rpx;margin:-5rpx 0 24rpx;color:#9b8c72;font-size:23rpx}.creator-credit image{width:46rpx;height:46rpx;border-radius:16rpx}</style>
