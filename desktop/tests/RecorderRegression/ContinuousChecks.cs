using System.Diagnostics;
using System.Globalization;
using System.Text.Json;
using Receiving.Native;

public static class ContinuousChecks {
 public static async Task<List<string>> Run(string root,string engine,string probe){
  var checks=new List<string>();
  void Check(bool ok,string text){if(!ok)throw new Exception(text);checks.Add(text);}
  async Task Pump(Recorder recorder,double seconds){var clock=Stopwatch.StartNew();while(clock.Elapsed.TotalSeconds<seconds){await recorder.HealthAsync();Check(recorder.Ready,"合成采集保持就绪");await Task.Delay(100);}}
  Recorder New(string name,double seconds){var r=new Recorder();r.Configure(new UserSettings{Directory=Path.Combine(root,name.Replace("synthetic-cont","c")),Engine=Environment.ProcessPath!,Camera=name,CaptureFormat="mjpeg",NotesEnabled=true,ProtectionEnabled=true},false);r.Probe=probe;r.MaxSegmentSeconds=seconds;return r;}
  List<VideoSegment> Segments(Recorder r)=>ArchiveLayout.Sidecars(r.DirectoryPath).Select(f=>ArchiveLayout.Read(r.DirectoryPath,f)).OrderBy(s=>s.FirstFrameAt).ToList();
  async Task<List<int>> Decode(VideoSegment segment){
   var output=segment.File+".codes.gray";
   var decoded=await Recorder.Run(engine,["-v","error","-xerror","-n","-i",segment.File,"-map","0:v:0","-vf","crop=320:24:0:696,scale=16:1:flags=neighbor,format=gray","-fps_mode","passthrough","-f","rawvideo",output],60);
   Check(decoded.Code==0&&decoded.Err=="","片段全帧解码无错误："+Path.GetFileName(segment.File));
   var bytes=File.ReadAllBytes(output);Check(bytes.Length>0&&bytes.Length%16==0,"可解码逐帧二进制计数器");
   var ids=new List<int>();for(var i=0;i<bytes.Length;i+=16){var id=0;for(var bit=0;bit<16;bit++)if(bytes[i+bit]>128)id|=1<<bit;ids.Add(id);}return ids;
  }
  Check(File.Exists(engine)&&File.Exists(probe),"真实 FFmpeg/ffprobe 可用");
  // A closed stream ending after moof has lost its payload. It must release the capture session.
  using(var truncated=new MemoryStream(new byte[]{0,0,0,8,109,111,111,102})){
   try{
    await FragmentedMp4Reader.ReadAsync(truncated,(_,_,_,_)=>Task.CompletedTask).WaitAsync(TimeSpan.FromSeconds(2));
    throw new Exception("缺少 mdat 的片段被接受");
   }catch(EndOfStreamException){Check(true,"采集连接在片段中断开时及时上报截断");}
  }
  var literal=Path.Combine(root,"tracking%d_%%_%06d.mp4");
  Check(ArchiveLayout.PatternFile(literal.Replace("tracking%d","tracking%%d"),7)==Path.Combine(root,"tracking%d_%_000007.mp4"),"分段文件名中的字面百分号不会被误当成序号");
  await using(var r=New("synthetic-cont",2.5)){
   // Comma and percent exercise both the muxer pattern and quoted CSV names.
   var context=new VideoContext{Source="无采购单",SessionId=801,BatchId=8,Tracking="TC,%d"};
   await r.StartAsync(context.Tracking,context.Key,context);var first=r.Current!;
   await r.SetEvidenceAsync("跨段保护",true);
   await r.StartAsync(context.Tracking,context.Key,context);Check(r.Current!.Id==first.Id,"重复扫码不重启采集");
   await Pump(r,3);
   context.LastSku="NEXT-SKU";context.ConfirmedQuantity=3;await r.UpdateContextAsync(context);
   await Pump(r,5);Check(r.Rollovers>=2,"真实连续采集至少跨越两次自动切段");
   await r.StopAsync("连续合成检验结束");var segments=Segments(r);
   Check(segments.Count>=3&&segments.All(s=>s.State=="saved"),"各段分别验证并将 saved 状态写回对应索引");
   Check(segments.All(s=>s.Tracking==context.Tracking&&s.BatchKey==context.Key&&s.Protected&&s.Note=="跨段保护"),"物流、批次、备注与售后保护跨段继承");
   Check(segments[0].Context.LastSku==""&&segments[^1].Context.LastSku=="NEXT-SKU","业务上下文更新不覆盖已关闭片段");
   Check(segments.All(s=>s.CaptureGaps.Count==0&&s.GapBeforeSeconds<.04),"正常合成源未产生或伪造采集缺失");
   Check(segments.Take(segments.Count-1).All(s=>Math.Abs(s.Duration-2.5)<.04),"2.5 秒分段按下一帧边界生效，时长未累计膨胀");
   for(var i=1;i<segments.Count;i++)Check(Math.Abs((segments[i].FirstFrameAt!.Value-segments[i-1].EndAt!.Value).TotalSeconds)<.04,"相邻索引的扫码定位时间连续");
   var all=new List<int>();
   foreach(var segment in segments){
    var meta=await Recorder.Run(probe,["-v","error","-show_entries","stream=start_time,codec_type,width,height,avg_frame_rate","-of","json",segment.File]);
    using var doc=JsonDocument.Parse(meta.Out);var stream=doc.RootElement.GetProperty("streams").EnumerateArray().Single();
    Check(meta.Code==0&&stream.GetProperty("codec_type").GetString()=="video"&&stream.GetProperty("width").GetInt32()==1280&&stream.GetProperty("height").GetInt32()==720&&Math.Abs(double.Parse(stream.GetProperty("start_time").GetString()!,CultureInfo.InvariantCulture))<.04,"各段可从局部零点回放，分辨率与单视频流保持");
    all.AddRange(await Decode(segment));
   }
   Check(all.Count>180&&all.Zip(all.Skip(1)).All(p=>p.Second==p.First+1),"可见时间码画面逐帧计数跨全部文件无缺帧、无重复");
   var starts=Directory.GetFiles(r.DirectoryPath,"capture-starts.jsonl",SearchOption.AllDirectories).SelectMany(File.ReadAllLines).ToArray();
   Check(starts.Length==1,"全部自动时长分段仅启动一个采集进程");
   await File.WriteAllTextAsync(Path.Combine(root,"continuous-frames.json"),JsonSerializer.Serialize(new{frames=all.Count,first=all[0],last=all[^1],segments=segments.Select(s=>new{s.File,s.Duration,s.FirstFrameAt,s.EndAt})},Recorder.JsonOptions));
  }
  async Task<List<int>> CheckFragmentCapture(string name,double limitSeconds,long sizeLimit=180_000){
   await using var r=New("synthetic-fragment",limitSeconds);r.DirectoryPath=Path.Combine(root,name switch{"synthetic-fragment-size-only"=>"fs","synthetic-fragment-size-duration"=>"fd","synthetic-fragment-size-duration-time-first"=>"ft",_=>throw new ArgumentOutOfRangeException(nameof(name))});r.MaxSegmentBytes=sizeLimit;
   if(limitSeconds>0)r.MaxSegmentSeconds=limitSeconds;
   var context=new VideoContext{Source="无采购单",SessionId=802,BatchId=9,Tracking="FC,%d"};
   await r.StartAsync(context.Tracking,context.Key,context);var first=r.Current!;await r.SetEvidenceAsync("分段保护",true);
   await Pump(r,9);Check(r.Rollovers>=1,"连续字节分段命中配置上限并持续采集（"+name+"）");
   var updates=context.Copy();updates.LastSku="FRAGMENT-UPDATE";updates.ConfirmedQuantity=8;await r.UpdateContextAsync(updates);
   var captureLogs=Directory.GetFiles(r.DirectoryPath,"capture-starts.jsonl",SearchOption.AllDirectories);
   Check(captureLogs.Length==1&&File.ReadAllLines(captureLogs[0]).Length==1,"大小分段期间只启动一次相机捕获进程（"+name+"）");
   await r.StopAsync("连续字节分段关闭测试");var segments=Segments(r);
   Check(segments.Count>=2&&segments.All(s=>s.State=="saved"),"连续字节分段逐段通过 ffprobe 并保存索引（"+name+"）");
   Check(segments.Take(segments.Count-1).All(s=>sizeLimit>180_000?new FileInfo(s.File).Length<sizeLimit:new FileInfo(s.File).Length>=sizeLimit&&new FileInfo(s.File).Length<sizeLimit+100_000),"按已触发的大小/时长边界旋转独立GOP（"+name+"）");
   Check(segments.All(s=>s.Tracking==context.Tracking&&s.BatchKey==context.Key&&s.Note=="分段保护"&&s.Protected),"物流、批次、备注及售后保护跨大小分段继承（"+name+"）");
   Check(segments[0].Context.LastSku==""&&segments[^1].Context.LastSku=="FRAGMENT-UPDATE","叠字业务上下文只更新后续片段（"+name+"）");
   Check(segments.All(s=>s.CaptureGaps.Count==0&&s.GapBeforeSeconds<.04),"大小分段索引连续对应采集时间轴（"+name+"）");
   var all=new List<int>();foreach(var s in segments)all.AddRange(await Decode(s));
   Check(all.Count>200&&all.Zip(all.Skip(1)).All(pair=>pair.Second==pair.First+1),"跨已旋转MP4逐帧解码且计数码没有丢帧或重复（"+name+"）");
   return all;
  }
  var sizeFrames=await CheckFragmentCapture("synthetic-fragment-size-only",0);
  Check(sizeFrames.Count>200,"大小单限保留足够逐帧录像证据");
  await CheckFragmentCapture("synthetic-fragment-size-duration",2);
  await CheckFragmentCapture("synthetic-fragment-size-duration-time-first",1,1_000_000);
  var timeFirst=Directory.GetFiles(Path.Combine(root,"ft"),"*.mp4.json",SearchOption.AllDirectories).Select(f=>ArchiveLayout.Read(Path.Combine(root,"ft"),f)).OrderBy(s=>s.FirstFrameAt).ToArray();
  Check(timeFirst.Take(timeFirst.Length-1).All(s=>s.Reason.Contains("时长上限")&&!s.Reason.Contains("大小")&&s.Duration>=1&&new FileInfo(s.File).Length<1_000_000),"并用大小与时长时保持先到先分段且时长可先触发");
  await using(var r=New("synthetic-fragment",0)){
   r.DirectoryPath=Path.Combine(root,"fdisk");r.MaxSegmentBytes=180_000;
   await r.StartAsync("DISK-FRAGMENT","isolated-fragment-disk");await Pump(r,3);
   r.FreeSpace=_=>0;await r.HealthAsync();var segments=Segments(r);
   Check(!r.Active&&r.Current!.State=="saved"&&r.Current.Reason.Contains("磁盘"),"连续大小分段命中磁盘停止阈值时正常结束并保存末段");
   Check(segments.Count>=1&&segments.All(s=>s.State=="saved"),"磁盘停止留下所有已核验、可回放的连续分段");
   var starts=Directory.GetFiles(r.DirectoryPath,"capture-starts.jsonl",SearchOption.AllDirectories);
   Check(starts.Length==1&&File.ReadAllLines(starts[0]).Length==1,"磁盘停止之前大小分段未重启采集进程");
  }
  await using(var r=New("synthetic-cont-gap",4)){
   await r.StartAsync("GAP","isolated-gap");await Pump(r,5);r.FreeSpace=_=>0;await r.HealthAsync();var segments=Segments(r);
   Check(!r.Active&&r.Current!.State=="saved"&&r.Current.Reason.Contains("磁盘"),"磁盘停止阈值仍会停止连续采集并验证末段");
   var gaps=segments.SelectMany(s=>s.CaptureGaps).ToArray();
   Check(gaps.Any(g=>Math.Abs(g.StartSeconds-1)<.04&&Math.Abs(g.EndSeconds-2)<.04),"一秒缺失保留于视频时间戳及回放缺失索引，未被补帧掩盖");
   Check(segments.All(s=>s.BatchKey=="isolated-gap"),"分段保持调用者原始批次键，不重新推导");
   var ids=await Decode(segments[0]);Check(ids.Zip(ids.Skip(1)).Any(p=>p.First==29&&p.Second==60),"缺帧合成源实际跳过30帧，验证器能区分缺失与连续");
  }
  await using(var r=New("synthetic-cont-gap-boundary",2)){
   await r.StartAsync("GAP-BOUNDARY","boundary");await Pump(r,4);await r.StopAsync();var segments=Segments(r);
   Check(segments.Any(s=>Math.Abs(s.GapBeforeSeconds-1)<.04),"恰好跨文件边界的一秒缺失写入后段索引");
  }
  await using(var r=New("synthetic-cont-badprobe",2)){
   r.Probe=Environment.ProcessPath!; // Fake metadata succeeds, packet verification deliberately fails.
   await r.StartAsync("BADPROBE","badprobe");await Pump(r,3);await r.StopAsync();var segments=Segments(r);
   Check(segments.Count>=2&&segments.All(s=>s.State=="interrupted"&&s.Reason.Contains("未验证")),"片段完整性验证失败不会伪报 saved");
  }
  await using(var r=New("synthetic-cont-failure",2)){
   await r.StartAsync("FAIL","failure");await Pump(r,3);r.SimulateWorkerFailureForTest();
   await Task.Delay(250);await r.HealthAsync();var segments=Segments(r);
   Check(!r.Active&&segments.Any(s=>s.State=="saved")&&segments[^1].State=="interrupted","进程异常保留此前已验证片段，末段明确标记中断");
  }
  return checks.Distinct().ToList();
 }
}
