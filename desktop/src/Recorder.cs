using System.Diagnostics;
using System.Net;
using System.Net.Sockets;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;
using System.Threading.Channels;
namespace Receiving.Native;

public sealed class Recorder : IAsyncDisposable {
 readonly SemaphoreSlim gate=new(1); readonly WorkerJob job=new();
 Process? proc;Task? frames,errors;VideoSegment? segment;bool stopping;long lastFrame,lastBytes,lastGrowth,lastOverlay;
 string lastError="",watermarkPath="",overlayEndpoint="";VideoContext liveContext=new();UserSettings options=new();
 bool continuousMode,fragmentMode;string continuousPattern="",continuousMarker="",continuousList="";int continuousNextIndex;
 readonly List<VideoSegment> continuousSegments=new();
 Task? fragmentReader,fragmentFinalizer;readonly SemaphoreSlim fragmentGate=new(1);volatile Exception? fragmentFailure;TcpListener? fragmentListener;Channel<(VideoSegment Segment,string Reason)>? fragmentFinalizeQueue;
 DateTimeOffset fragmentWallOrigin;double fragmentMediaOrigin,fragmentMediaEnd;long fragmentBytes;double fragmentDuration;int fragmentCount;byte[]? fragmentHeader;
 readonly object errorLock=new();readonly Queue<string> recentErrors=new();
 public event Action<byte[]>? Frame;public event Action? Changed;public event Action<string>? Cue;
 public string Engine{get;set;}="ffmpeg.exe";public string Probe{get;set;}="ffprobe.exe";public string Camera{get;set;}="HBS Camera";
 public string DirectoryPath{get;set;}="";public string Resolution{get;set;}="1280x720";public double FrameRate{get;set;}=30;public string CaptureFormat{get;set;}="auto";
 public bool RequireDiskConfiguration{get;set;}=true;
 public long MinFreeBytes{get;set;} public long WarningFreeBytes{get;set;}
 // 单段上限（0=不限）：达到后正常收尾当前段（与手动结束同样验证、写索引），并为同一物流单自动续录新段。
 public long MaxSegmentBytes{get;set;} public double MaxSegmentSeconds{get;set;}
 public int Rollovers{get;private set;} public string LastRollover{get;private set;}="";
 public Func<string,long> FreeSpace{get;set;}=p=>new DriveInfo(Path.GetPathRoot(Path.GetFullPath(p))!).AvailableFreeSpace;
 public string Warning{get;private set;}="";public string Status{get;private set;}="未录制";
 public VideoSegment? Current=>segment;public bool Active=>proc!=null;
 public bool Ready=>proc!=null&&!proc.HasExited&&!stopping&&segment?.State=="recording";
 public double FrameAge=>lastFrame==0?double.PositiveInfinity:Stopwatch.GetElapsedTime(lastFrame).TotalSeconds;
 public bool DiskConfigured=>!RequireDiskConfiguration||options.DiskConfigured;
 public UserSettings Options=>options.Copy();
 public static JsonSerializerOptions JsonOptions=ArchiveLayout.Json;
 public void Configure(UserSettings settings,bool requireDisk=true) {
  if(Active)throw new InvalidOperationException("录制中不能更改视频配置");
  options=settings.Copy();RequireDiskConfiguration=requireDisk;Camera=settings.Camera;Resolution=settings.Resolution;FrameRate=settings.FrameRate;CaptureFormat=settings.CaptureFormat;
  DirectoryPath=settings.Directory;Engine=settings.Engine;
  MinFreeBytes=settings.StopGb==null?0:(long)decimal.Ceiling(settings.StopGb.Value*1024*1024*1024);
  WarningFreeBytes=settings.WarningGb==null?0:(long)decimal.Ceiling(settings.WarningGb.Value*1024*1024*1024);Warning="";
  var limits=settings.Copy();limits.NormalizeLegacySegmentSize();MaxSegmentBytes=UserSettings.SegmentBytes(limits.MaxSegmentGb);MaxSegmentSeconds=settings.MaxSegmentMinutes*60.0;
 }
 public string Diagnostics {get {string tail;lock(errorLock)tail=string.Join(Environment.NewLine,recentErrors);return $"版本：4.1.15\n状态：{Status}\n提醒：{Warning}\n相机：{Camera}\n请求：{Resolution} / {FrameRate}fps / {CaptureFormat}\n实际：{segment?.EffectiveMode}\n磁盘阈值：{options.WarningGb?.ToString()??"未配置"} GB 预警 / {options.StopGb?.ToString()??"未配置"} GB 停止\n单段上限：{LimitText(MaxSegmentBytes,MaxSegmentSeconds)}；本单自动分段 {Rollovers} 次{(LastRollover==""?"":"（最近："+LastRollover+"）")}\n分段方式：{SegmentationMode}\n退出码：{segment?.ExitCode?.ToString()??"未退出/未知"}\n原因：{segment?.Reason}\n录像：{segment?.File}\n日志：{(segment==null?"尚未开始":segment.File+".log")}\n\n录像进程最近输出：\n{(string.IsNullOrWhiteSpace(tail)?"（无错误输出）":tail)}";}}
 public string SegmentationMode=>MaxSegmentBytes>0?"大小上限已启用：同一采集进程按独立GOP连续切段（大小/时长先到先分段）":MaxSegmentSeconds>0?"按时长由同一进程连续采集切段（对齐下一视频帧）":"不自动分段";
 string ErrorTail(){lock(errorLock)return string.Join(Environment.NewLine,recentErrors);}
 public static ProcessStartInfo StartInfo(string exe,IEnumerable<string> args,string? dir=null){var s=new ProcessStartInfo(exe){UseShellExecute=false,CreateNoWindow=true,RedirectStandardInput=true,RedirectStandardOutput=true,RedirectStandardError=true,StandardErrorEncoding=Encoding.UTF8};foreach(var a in args)s.ArgumentList.Add(a);if(dir!=null)s.WorkingDirectory=dir;return s;}
 public static async Task<(int Code,string Out,string Err)> Run(string exe,IEnumerable<string> args,int seconds=20){using var p=Process.Start(StartInfo(exe,args))??throw new Exception("进程启动失败");var o=p.StandardOutput.ReadToEndAsync();var e=p.StandardError.ReadToEndAsync();try{await p.WaitForExitAsync().WaitAsync(TimeSpan.FromSeconds(seconds));}catch{if(!p.HasExited)p.Kill(true);throw;}return(p.ExitCode,await o,await e);}
 public async Task<List<string>> Cameras(){var r=await Run(Engine,["-hide_banner","-list_devices","true","-f","dshow","-i","dummy"]);return Regex.Matches(r.Err,"\"([^\"]+)\" \\(video\\)").Select(m=>m.Groups[1].Value).Distinct().ToList();}
 public async Task<List<CameraMode>> CameraModes(){var r=await Run(Engine,["-hide_banner","-list_options","true","-f","dshow","-i","video="+Camera]);return CameraMode.Parse(r.Err);}
 void Notify(string status){Status=status;Changed?.Invoke();}
 void Persist(){if(segment!=null)ArchiveLayout.Write(DirectoryPath,segment);}
 void Sound(string kind)=>Cue?.Invoke(kind);
 public Task StartAsync(string tracking,string key)=>StartAsync(tracking,key,null);
 public async Task StartAsync(string tracking,string key,VideoContext? context){await gate.WaitAsync();try{
  if(proc!=null&&segment?.BatchKey==key&&segment.Tracking==tracking&&!proc.HasExited){Sound("duplicate");return;}
  Rollovers=0;LastRollover="";await StartCore(tracking,key,context,"换物流单");
 }finally{gate.Release();}}
 // Caller holds the gate when changing the active camera session.
 async Task StartCore(string tracking,string key,VideoContext? context,string stopReason){try{
  await StopCore(stopReason);options.ValidateTracking(tracking);
  if(!DiskConfigured)throw new InvalidOperationException("请先在设置 → 视频举证中填写磁盘预警和停止GB，满足预警 > 停止 > 0");
  Directory.CreateDirectory(ArchiveLayout.Checked(DirectoryPath,DirectoryPath,true));
  var available=FreeSpace(DirectoryPath);if(available<=MinFreeBytes)throw new IOException("磁盘剩余空间已达到停止阈值，未开始录像；请在设置中核对阈值或手动清理");
  liveContext=(context??VideoContext.For(tracking,key)).Copy();liveContext.Tracking=tracking;
  // Re-enumerate at every start, including explicitly selected formats.
  // A saved high-resolution request must never silently become a lower mode.
  var mode=CameraMode.Choose(await CameraModes(),Resolution,FrameRate,CaptureFormat);
  // The stock segment muxer supports time, not a byte threshold. When a byte
  // limit is enabled, keep one FFmpeg capture alive and rotate complete
  // fragmented-MP4 GOPs in managed code. Time-only limits retain the segment
  // muxer path, whose frame-aligned boundaries and CSV timing are established.
  continuousMode=MaxSegmentSeconds>0&&MaxSegmentBytes<=0;fragmentMode=MaxSegmentBytes>0;continuousSegments.Clear();continuousNextIndex=0;continuousPattern="";continuousMarker="";continuousList="";fragmentFailure=null;fragmentHeader=null;fragmentBytes=0;fragmentDuration=0;fragmentCount=0;fragmentFinalizeQueue=fragmentMode?Channel.CreateBounded<(VideoSegment,string)>(new BoundedChannelOptions(4){FullMode=BoundedChannelFullMode.Wait,SingleReader=true,SingleWriter=true}):null;
  if(continuousMode||fragmentMode){
   var reservation=ArchiveLayout.ReserveContinuous(DirectoryPath,liveContext,DateTimeOffset.Now);
   continuousPattern=reservation.Pattern;continuousMarker=reservation.Marker;continuousList=ArchiveLayout.Checked(DirectoryPath,reservation.FirstFile+".segments.csv");
   segment=new VideoSegment{File=reservation.FirstFile,Tracking=tracking,BatchKey=key,Context=liveContext.Copy(),RequestedAt=DateTimeOffset.Now};
   continuousSegments.Add(segment);
  }else segment=ArchiveLayout.Reserve(DirectoryPath,liveContext,key,DateTimeOffset.Now);
  segment.EffectiveMode="等待核验输入流："+mode;Persist();
  var day=Path.GetDirectoryName(segment.File)!;var watermark="wm_"+segment.Id+".txt";watermarkPath=ArchiveLayout.Checked(DirectoryPath,Path.Combine(day,watermark));
  File.WriteAllText(watermarkPath,OverlayText(options,liveContext,DateTimeOffset.Now),new UTF8Encoding(false));lastOverlay=Stopwatch.GetTimestamp();
  overlayEndpoint=VideoOverlay.NewEndpoint();
  var transforms=new List<string>();
  if(options.Rotation==90)transforms.Add("transpose=1");else if(options.Rotation==270)transforms.Add("transpose=2");else if(options.Rotation==180){transforms.Add("hflip");transforms.Add("vflip");}
  if(options.Mirror)transforms.Add("hflip");
  var font=Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Fonts),"msyh.ttc").Replace('\\','/').Replace(":","\\:");
  // The initial text file is immutable. Updates change the filter's in-memory
  // text with an acknowledged command, never a file being mmap/read by FFmpeg.
  transforms.Add($"drawtext=fontfile='{font}':textfile={watermark}:reload=0:expansion=none:fontsize=24:fontcolor=white:box=1:boxcolor=black@0.5:boxborderw=6:x=12:y=12");
  transforms.Add(VideoOverlay.Filter(overlayEndpoint));
  var filter="[0:v]"+string.Join(',',transforms)+"[annotated];[annotated]split=2[v][p];[p]scale=480:270:force_original_aspect_ratio=decrease,pad=480:270:(ow-iw)/2:(oh-ih)/2,fps=5,format=bgr24[preview]";
  // Keep the device capture clock. Replacing it with packet-read wallclock time
  // turns buffered reads/scheduling jitter into duplicate PTS and dropped frames.
  // Do not mask genuine capture gaps with forced CFR, setpts, or frame synthesis.
  var args=new List<string>{"-hide_banner","-loglevel","info","-n","-f","dshow","-rtbufsize","256M","-thread_queue_size","512","-framerate",mode.Fps.ToString(System.Globalization.CultureInfo.InvariantCulture),"-video_size",$"{mode.Width}x{mode.Height}","-use_video_device_timestamps","1","-probesize","32","-analyzeduration","0","-fpsprobesize","0"};
  args.AddRange(mode.Format=="mjpeg"?new[]{"-vcodec","mjpeg"}:new[]{"-pixel_format",mode.Format});
  var gop=fragmentMode?Math.Max(1,(int)Math.Ceiling(mode.Fps/5)): (int)Math.Ceiling(Math.Max(15,mode.Fps));
  args.AddRange(new[]{"-i","video="+Camera,"-filter_complex_threads","2","-filter_complex",filter,"-map","[v]","-an","-c:v","libx264","-threads","2","-preset","veryfast","-crf",options.Quality.ToString(),"-g",gop.ToString(System.Globalization.CultureInfo.InvariantCulture),"-pix_fmt","yuv420p","-flush_packets","1"});
  if(continuousMode){
   var seconds=MaxSegmentSeconds.ToString(System.Globalization.CultureInfo.InvariantCulture);
   // Local playback timestamps, with the capture clock retained in the CSV.
   // No B frames: each new MP4 starts on its boundary without decode preroll.
   args.AddRange(new[]{"-bf","0","-force_key_frames","expr:gte(t,n_forced*"+seconds+")","-fps_mode","passthrough","-f","segment","-segment_time",seconds,"-segment_list",Path.GetFileName(continuousList),"-segment_list_type","csv","-segment_format","mp4","-segment_format_options","movflags=+frag_keyframe+empty_moov+default_base_moof","-reset_timestamps","1",Path.GetFileName(continuousPattern)});
  }else if(fragmentMode){
   fragmentListener=new TcpListener(IPAddress.Loopback,0);fragmentListener.Start();var port=((IPEndPoint)fragmentListener.LocalEndpoint).Port;
   var flags="+frag_keyframe+empty_moov+default_base_moof+omit_tfhd_offset+skip_sidx";
   // A shorter GOP bounds byte-limit overshoot while keeping each managed
   // fragment independently decodable. The capture clock remains untouched.
   args.AddRange(new[]{"-bf","0","-fps_mode","passthrough","-movflags",flags,"-f","mp4",$"tcp://127.0.0.1:{port}"});
  }else args.AddRange(new[]{"-movflags","+frag_keyframe+empty_moov+default_base_moof","-f","mp4",Path.GetFileName(segment.File)});
  args.AddRange(new[]{"-map","[preview]","-an","-c:v","rawvideo","-threads","1","-f","rawvideo","pipe:1"});
  lastFrame=0;lastError="";lock(errorLock)recentErrors.Clear();stopping=false;
  var logFile=segment.File+".log";File.WriteAllText(logFile,$"开始：{DateTimeOffset.Now:O}\n相机：{Camera}\n请求：{Resolution}/{FrameRate}fps/{CaptureFormat}\n实际：{mode}\n{SegmentationMode}\n",new UTF8Encoding(false));
  if(fragmentMode)File.WriteAllBytes(ArchiveLayout.Checked(DirectoryPath,segment.File),Array.Empty<byte>());
  proc=Process.Start(StartInfo(Engine,args,day))??throw new Exception("录像进程未启动");var p=proc;job.Add(p);if(continuousMarker!=""){try{File.Delete(ArchiveLayout.Checked(DirectoryPath,continuousMarker));}catch{}}lastBytes=0;lastGrowth=Stopwatch.GetTimestamp();
  if(fragmentMode){fragmentFinalizer=Task.Run(()=>ProcessFragmentFinalizationsAsync(fragmentFinalizeQueue!.Reader));fragmentReader=Task.Run(()=>ConsumeFragmentCaptureAsync(fragmentListener!));}
  var ready=new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
  var inputMode=new TaskCompletionSource<string>(TaskCreationOptions.RunContinuationsAsynchronously);
  frames=Task.Run(async()=>{try{while(true){var data=new byte[480*270*3];await p.StandardOutput.BaseStream.ReadExactlyAsync(data);lastFrame=Stopwatch.GetTimestamp();ready.TrySetResult();Frame?.Invoke(data);}}catch(Exception ex)when(ex is IOException or EndOfStreamException or ObjectDisposedException){ready.TrySetException(new IOException("相机未输出画面："+lastError));}});
  errors=Task.Run(async()=>{try{while(await p.StandardError.ReadLineAsync() is string line){if(line.TrimStart().StartsWith("Stream #0:0",StringComparison.Ordinal)&&line.Contains("Video:"))inputMode.TrySetResult(line);lastError=line;lock(errorLock){recentErrors.Enqueue(line);while(recentErrors.Count>12)recentErrors.Dequeue();}try{await File.AppendAllTextAsync(logFile,line+Environment.NewLine);}catch{}}}catch(IOException){}});
  Notify("相机启动中…");await ready.Task.WaitAsync(TimeSpan.FromSeconds(15));if(p.HasExited)throw new IOException("录像进程提前退出");
  mode.VerifyInput(await inputMode.Task.WaitAsync(TimeSpan.FromSeconds(5)));segment.EffectiveMode=mode.ToString();
  segment.FirstFrameAt=DateTimeOffset.Now;segment.State="recording";Persist();if(continuousMode)await RefreshContinuousSegmentsAsync();Notify("正在录制 · "+mode);Sound("start");UpdateDiskWarning(available);
 }catch(Exception ex){
  if(proc!=null)await StopCore("启动失败："+ex.Message,true);
  else if(segment?.State=="starting"){segment.State="interrupted";segment.Reason="启动失败："+ex.Message;segment.EndAt=DateTimeOffset.Now;Persist();}
   fragmentListener?.Stop();fragmentListener=null;ReleaseContinuousReservation();Notify("未就绪："+ex.Message);Sound("error");CleanupOverlay();throw;
 }}
 public static string LimitText(long maxBytes,double maxSeconds)=>maxBytes<=0&&maxSeconds<=0?"不限":string.Join(" / ",new[]{maxSeconds>0?$"{maxSeconds/60:0.##} 分钟":"",maxBytes>0?SizeText(maxBytes):""}.Where(x=>x!=""))+"（先到先分段）";
 // 单段大小统一按 GB 显示（1 GB = 1024 MB）；不足 0.01 GB 的旧 MB 配置保留更多位小数，避免显示成 0 GB。
 public static string SizeText(long bytes){var gb=bytes/1073741824m;return (gb>=0.01m?decimal.Round(gb,2):decimal.Round(gb,6)).ToString("0.######",System.Globalization.CultureInfo.InvariantCulture)+" GB";}
 // Pure decision used by HealthAsync; "" means keep recording. 0 or less disables a limit.
 public static string SegmentLimitReason(long maxBytes,double maxSeconds,long bytes,double seconds){
  if(maxSeconds>0&&seconds>=maxSeconds)return $"时长上限 {maxSeconds/60:0.##} 分钟";
  if(maxBytes>0&&bytes>=maxBytes)return $"大小上限 {SizeText(maxBytes)}";
  return "";
 }
 string ContinuousBoundaryReason()=>$"达到单段时长上限 {MaxSegmentSeconds/60:0.##} 分钟，连续采集分段";
 async Task ReadCaptureTimingAsync(VideoSegment item){
  using var p=Process.Start(StartInfo(Probe,["-v","error","-select_streams","v:0","-show_entries","packet=pts_time,duration_time","-of","csv=p=0",item.File]))??throw new IOException("时间轴探测未启动");
  var error=p.StandardError.ReadToEndAsync();
  var scan=Task.Run(async()=>{
   double? first=null;double end=0;var gaps=new List<VideoCaptureGap>();
   while(await p.StandardOutput.ReadLineAsync() is string line){
    var parts=line.Split(',');
    if(parts.Length<2||!double.TryParse(parts[0],System.Globalization.NumberStyles.Float,System.Globalization.CultureInfo.InvariantCulture,out var at)||!double.TryParse(parts[1],System.Globalization.NumberStyles.Float,System.Globalization.CultureInfo.InvariantCulture,out var length)||!double.IsFinite(at)||!double.IsFinite(length)||length<=0)throw new IOException("无效的采集时间戳");
    first??=at;
    if(at>end+Math.Max(.1,1.5/FrameRate)&&end>0)gaps.Add(new(end-first.Value,at-first.Value));
    // Containers can stretch the preceding sample across a capture dropout;
    // that is held imagery, not evidence that frames were captured in the gap.
    end=Math.Max(end,at+Math.Min(length,1/FrameRate));
   }
   if(first==null)throw new IOException("片段没有可核验的视频包");
   item.Duration=end-first.Value;item.CaptureGaps=gaps;
  });
  try{await Task.WhenAll(scan,p.WaitForExitAsync()).WaitAsync(TimeSpan.FromSeconds(30));if(p.ExitCode!=0||!string.IsNullOrWhiteSpace(await error))throw new IOException("采集时间轴未验证："+await error);}
  catch{if(!p.HasExited)p.Kill(true);throw;}
 }
 async Task<bool> VerifyContinuousSegmentAsync(VideoSegment item,string reason,int? exitCode,bool abnormal){
  item.ExitCode=exitCode;item.ErrorDetail=ErrorTail();item.Reason=reason;item.State="interrupted";
  try{
   var r=await Run(Probe,["-v","error","-show_entries","format=duration:stream=codec_type","-of","json",item.File]);
   using var j=JsonDocument.Parse(r.Out);var duration=j.RootElement.GetProperty("format").GetProperty("duration").GetString();
   item.Duration=double.Parse(duration!,System.Globalization.CultureInfo.InvariantCulture);
   var streams=j.RootElement.GetProperty("streams").EnumerateArray().Select(s=>s.GetProperty("codec_type").GetString()).ToArray();
   if(r.Code==0&&string.IsNullOrWhiteSpace(r.Err)&&item.Duration>0&&double.IsFinite(item.Duration)&&File.Exists(item.File)&&new FileInfo(item.File).Length>0&&streams.Contains("video")&&!streams.Contains("audio")){
    await ReadCaptureTimingAsync(item);item.EndAt=item.FirstFrameAt?.AddSeconds(item.Duration);
    if(!abnormal)item.State="saved";
   }
  }catch(Exception ex){item.Reason+="；文件完整性未验证："+ex.Message;}
  if(item.CaptureGaps.Count>0)item.Reason+=$"；采集时间轴存在 {item.CaptureGaps.Count} 处缺失，回放查看缺失标记";
  item.EndAt??=DateTimeOffset.Now;ArchiveLayout.Write(DirectoryPath,item);return item.State=="saved";
 }
 async Task ConsumeFragmentCaptureAsync(TcpListener listener){
  try{
   using var client=await listener.AcceptTcpClientAsync();using var stream=client.GetStream();
   await FragmentedMp4Reader.ReadAsync(stream,async (header,fragment,start,duration)=>{
    await fragmentGate.WaitAsync();try{await AcceptFragmentAsync(header,fragment,start,duration);}finally{fragmentGate.Release();}
   });
  }catch(Exception ex){fragmentFailure=ex;lastError="连续分段读取失败："+ex.Message;lock(errorLock){recentErrors.Enqueue(lastError);while(recentErrors.Count>12)recentErrors.Dequeue();}}
 }
 async Task ProcessFragmentFinalizationsAsync(ChannelReader<(VideoSegment Segment,string Reason)> queue){
  await foreach(var row in queue.ReadAllAsync()){
   await FinalizeFragmentSegmentAsync(row.Segment,row.Reason,null,false);
   if(row.Segment.State!="saved")fragmentFailure??=new IOException("连续独立分段未通过完整性验证");
  }
 }
 async Task AcceptFragmentAsync(byte[] header,byte[] fragment,double start,double duration){
  if(segment==null||!fragmentMode)throw new IOException("连续分段没有当前录像索引");
  if(fragmentHeader==null){fragmentHeader=header;fragmentMediaOrigin=start;fragmentMediaEnd=start;fragmentWallOrigin=segment.FirstFrameAt??DateTimeOffset.Now;File.WriteAllBytes(ArchiveLayout.Checked(DirectoryPath,segment.File),header);fragmentBytes=header.LongLength;Persist();}
  var hitBytes=MaxSegmentBytes>0&&fragmentCount>0&&fragmentBytes>=MaxSegmentBytes;
  var hitTime=MaxSegmentSeconds>0&&fragmentCount>0&&fragmentDuration>=MaxSegmentSeconds;
  if(hitBytes||hitTime){
   var boundary=hitBytes&&hitTime?"大小及时长上限":hitBytes?"大小上限": "时长上限";
   var previous=segment;var previousEnd=fragmentMediaEnd;
   var nextPath=ArchiveLayout.Checked(DirectoryPath,ArchiveLayout.PatternFile(continuousPattern,continuousSegments.Count));
   var next=new VideoSegment{File=nextPath,Tracking=previous.Tracking,BatchKey=previous.BatchKey,Context=liveContext.Copy(),RequestedAt=fragmentWallOrigin.AddSeconds(start-fragmentMediaOrigin),FirstFrameAt=fragmentWallOrigin.AddSeconds(start-fragmentMediaOrigin),State="recording",EffectiveMode=previous.EffectiveMode,Note=previous.Note,Protected=previous.Protected};
   next.GapBeforeSeconds=Math.Max(0,start-previousEnd);continuousSegments.Add(next);segment=next;Rollovers++;LastRollover=$"{DateTimeOffset.Now:HH:mm:ss} 连续采集分段";
   fragmentBytes=fragmentHeader.LongLength;fragmentDuration=0;fragmentCount=0;
   File.WriteAllBytes(ArchiveLayout.Checked(DirectoryPath,next.File),fragmentHeader);Persist();
   // Probe/remux complete GOPs on a bounded background queue. Preview, camera
   // capture and fragment delivery stay independent of segment finalization.
   var reason=$"达到单段{boundary}，连续采集按独立GOP切段";
   if(!fragmentFinalizeQueue!.Writer.TryWrite((previous,reason)))await fragmentFinalizeQueue.Writer.WriteAsync((previous,reason));
   Notify($"正在录制 · 自动连续分段第 {Rollovers+1} 段 · {next.EffectiveMode}");
  }
  if(fragmentCount==0&&segment.FirstFrameAt==null)segment.FirstFrameAt=fragmentWallOrigin.AddSeconds(start-fragmentMediaOrigin);
  using(var output=new FileStream(ArchiveLayout.Checked(DirectoryPath,segment.File),FileMode.Append,FileAccess.Write,FileShare.Read)){await output.WriteAsync(fragment);await output.FlushAsync();}
  fragmentBytes+=fragment.LongLength;fragmentDuration+=duration;fragmentCount++;fragmentMediaEnd=Math.Max(fragmentMediaEnd,start+duration);
  segment.EndAt=segment.FirstFrameAt?.AddSeconds(fragmentDuration);segment.Duration=fragmentDuration;Persist();lastBytes=fragmentBytes;lastGrowth=Stopwatch.GetTimestamp();
 }
 async Task FinalizeFragmentSegmentAsync(VideoSegment item,string reason,int? exitCode,bool abnormal){
  if(item.State is not ("recording" or "starting"))return;
  item.Reason=reason;item.ExitCode=exitCode;item.ErrorDetail=ErrorTail();item.State="interrupted";
  try{
   if(fragmentFailure!=null)throw new IOException(fragmentFailure.Message,fragmentFailure);
   if(!File.Exists(ArchiveLayout.Checked(DirectoryPath,item.File))||new FileInfo(item.File).Length<=0)throw new IOException("连续分段没有输出文件");
   var remux=ArchiveLayout.Checked(DirectoryPath,item.File+".remux."+Guid.NewGuid().ToString("N")+".mp4");
   var r=await Run(Engine,["-hide_banner","-loglevel","error","-y","-i",item.File,"-map","0:v:0","-an","-c","copy","-movflags","+frag_keyframe+empty_moov+default_base_moof",remux],60);
   if(r.Code!=0||!string.IsNullOrWhiteSpace(r.Err)||!File.Exists(remux)||new FileInfo(remux).Length==0)throw new IOException("独立片段重封装失败："+r.Err);
   File.Move(remux,item.File,true);
   await VerifyContinuousSegmentAsync(item,reason,exitCode,abnormal||fragmentFailure!=null);
  }catch(Exception ex){item.Reason+="；文件完整性未验证："+ex.Message;item.EndAt??=DateTimeOffset.Now;ArchiveLayout.Write(DirectoryPath,item);}
 }
 async Task FinishFragmentCaptureAsync(string reason,int? exitCode,bool abnormal){
  await fragmentGate.WaitAsync();
  try{
   var current=continuousSegments.LastOrDefault();
   if(current!=null){var finalReason=reason+(fragmentFailure==null?"":"；连续分段读取失败");if(!fragmentFinalizeQueue!.Writer.TryWrite((current,finalReason)))await fragmentFinalizeQueue.Writer.WriteAsync((current,finalReason));}
   fragmentFinalizeQueue!.Writer.TryComplete();
  }finally{fragmentGate.Release();}
  if(fragmentFinalizer!=null)await fragmentFinalizer;
  if(continuousSegments.LastOrDefault() is { } last){last.ExitCode=exitCode;if(abnormal||fragmentFailure!=null)last.State="interrupted";last.ErrorDetail=ErrorTail();ArchiveLayout.Write(DirectoryPath,last);}
 }
 // Called while the capture process is alive and after it has closed a prior
 // numbered file.  The current file is never finalized until the next file
 // appears or the process is stopping, so ffprobe never races an open muxer.
 async Task RefreshContinuousSegmentsAsync(bool final=false,int? exitCode=null,bool abnormal=false,string finalReason="录像结束"){
  if(!continuousMode||continuousPattern=="")return;
  var times=new Dictionary<string,(double Start,double End)>(StringComparer.OrdinalIgnoreCase);
  if(File.Exists(continuousList)){
   using var reader=new StreamReader(new FileStream(ArchiveLayout.Checked(DirectoryPath,continuousList),FileMode.Open,FileAccess.Read,FileShare.ReadWrite|FileShare.Delete));
   while(await reader.ReadLineAsync() is string line){
    var match=Regex.Match(line,"^(?:\"(?<file>(?:[^\"]|\"\")*)\"|(?<file>[^,]*)),(?<start>[0-9.eE+\\-]+),(?<end>[0-9.eE+\\-]+)$");
    if(match.Success&&double.TryParse(match.Groups["start"].Value,System.Globalization.NumberStyles.Float,System.Globalization.CultureInfo.InvariantCulture,out var start)&&double.TryParse(match.Groups["end"].Value,System.Globalization.NumberStyles.Float,System.Globalization.CultureInfo.InvariantCulture,out var end)&&double.IsFinite(start)&&double.IsFinite(end)&&end>=start)times[match.Groups["file"].Value.Replace("\"\"","\"")]=(start,end);
   }
  }
  var origin=continuousSegments[0].FirstFrameAt??continuousSegments[0].RequestedAt;
  void ApplyTime(VideoSegment item){if(times.TryGetValue(Path.GetFileName(item.File),out var t)){
   item.FirstFrameAt=origin.AddSeconds(t.Start);item.RequestedAt=item.FirstFrameAt.Value;
   var index=continuousSegments.IndexOf(item);if(index>0)item.GapBeforeSeconds=Math.Max(0,(item.FirstFrameAt.Value-(continuousSegments[index-1].EndAt??origin)).TotalSeconds);
  }}
  for(var i=continuousNextIndex;;i++){
   var path=ArchiveLayout.Checked(DirectoryPath,ArchiveLayout.PatternFile(continuousPattern,i));
   if(!File.Exists(path))break;
   if(i>=continuousSegments.Count){
    var previous=continuousSegments.LastOrDefault();
    if(previous!=null&&previous.State=="recording"){
     // The CSV is flushed after a file is closed. Defer discovery if it has
     // not caught up yet; never probe a file that may still be open.
     if(!times.ContainsKey(Path.GetFileName(previous.File)))break;
     ApplyTime(previous);await VerifyContinuousSegmentAsync(previous,ContinuousBoundaryReason(),null,false);
    }
    var next=new VideoSegment{File=path,Tracking=previous!.Tracking,BatchKey=previous.BatchKey,Context=liveContext.Copy(),RequestedAt=previous.EndAt??DateTimeOffset.Now,FirstFrameAt=previous.EndAt,State="recording",EffectiveMode=previous.EffectiveMode,Note=previous.Note,Protected=previous.Protected};
    ApplyTime(next);next.GapBeforeSeconds=Math.Max(0,((next.FirstFrameAt??origin)-(previous.EndAt??origin)).TotalSeconds);
    continuousSegments.Add(next);segment=next;Rollovers++;LastRollover=$"{DateTimeOffset.Now:HH:mm:ss} 连续采集分段";
    var log=path+".log";if(!File.Exists(log))File.WriteAllText(log,$"由同一采集进程连续切段：{DateTimeOffset.Now:O}\n{ContinuousBoundaryReason()}\n",new UTF8Encoding(false));
    lastBytes=0;lastGrowth=Stopwatch.GetTimestamp();Persist();Notify($"正在录制 · 自动连续分段第 {Rollovers+1} 段 · {next.EffectiveMode}");Changed?.Invoke();
   }
   continuousNextIndex=i;
  }
  if(final){
   var current=continuousSegments.LastOrDefault();
   if(current!=null&&current.State is "recording" or "starting"){
    ApplyTime(current);
    if(continuousSegments.Count>1){var previous=continuousSegments[^2];current.GapBeforeSeconds=Math.Max(0,((current.FirstFrameAt??origin)-(previous.EndAt??origin)).TotalSeconds);}
    await VerifyContinuousSegmentAsync(current,finalReason+(abnormal?"；录像异常":""),exitCode,abnormal||exitCode!=0);
   }
  }
 }
 void ReleaseContinuousReservation(){if(continuousMarker!=""){try{File.Delete(ArchiveLayout.Checked(DirectoryPath,continuousMarker));}catch{}}continuousMarker="";}
 // Caller holds the gate: finalize the current segment exactly like a normal stop, then start the next one for the same tracking/key.
 async Task RolloverCore(string limit){
  var previous=segment!;var tracking=previous.Tracking;var key=previous.BatchKey;var context=liveContext.Copy();
  try{await StartCore(tracking,key,context,"达到单段"+limit+"，已正常收尾并自动续录新段");}
  catch(Exception ex){LastRollover=$"{DateTimeOffset.Now:HH:mm:ss} {limit}，续录失败";Notify("已达单段"+limit+"："+(previous.State=="saved"?"上一段已保存":"上一段异常，请核对文件")+"，但自动续录新段失败："+ex.Message+"；请重新确认物流单或点“继续本单新一段”");return;}
  Rollovers++;LastRollover=$"{DateTimeOffset.Now:HH:mm:ss} {limit}";
  Notify($"正在录制 · 已达单段{limit}，自动续录第 {Rollovers+1} 段（上一段{(previous.State=="saved"?"已保存":"异常，请核对文件")}） · {segment?.EffectiveMode}");
 }
 public async Task UpdateContextAsync(VideoContext context){await gate.WaitAsync();try{if(continuousMode)await RefreshContinuousSegmentsAsync();if(segment!=null&&segment.BatchKey==context.Key&&File.Exists(ArchiveLayout.Checked(DirectoryPath,segment.File))){liveContext=context.Copy();segment.Context=liveContext.Copy();if(Active){try{await UpdateOverlayAsync();}catch(Exception ex){await StopCore("业务叠字更新失败："+ex.Message,true);Notify("录像已停：叠字更新失败，请复制录像诊断");throw;}}Persist();}}finally{gate.Release();}}
 public async Task RefreshMetadataAsync(string path){await gate.WaitAsync();try{
  if(Active)throw new InvalidOperationException("请先结束录像再刷新文件元数据");
  if(!File.Exists(ArchiveLayout.Checked(DirectoryPath,path))){if(segment?.File==path){segment=null;liveContext=new();Notify("录像文件已移除；未录制");}return;}
  var fresh=ArchiveLayout.Read(DirectoryPath,path+".json");if(segment!=null&&fresh.Id!=segment.Id)throw new IOException("录像标识不匹配，拒绝替换当前片段");
  segment=fresh;liveContext=fresh.Context.Copy();Changed?.Invoke();
 }finally{gate.Release();}}
 public async Task SetEvidenceAsync(string note,bool protect){await gate.WaitAsync();try{
  if(continuousMode)await RefreshContinuousSegmentsAsync();
  if(segment==null)throw new InvalidOperationException("尚无录像");
  if(!File.Exists(ArchiveLayout.Checked(DirectoryPath,segment.File)))throw new IOException("录像文件已移动或删除，请刷新索引");
  var fresh=ArchiveLayout.Read(DirectoryPath,segment.File+".json");if(fresh.Id!=segment.Id)throw new IOException("录像索引已变化，请刷新");
  if(note!=fresh.Note&&!options.NotesEnabled)throw new InvalidOperationException("请先在设置中开启备注功能");
  if(protect!=fresh.Protected&&!options.ProtectionEnabled)throw new InvalidOperationException("请先在设置中开启售后保护；关闭功能不会解除已有保护");
  if(note.Length>300||note.Contains('\0'))throw new ArgumentException("备注最多300字");segment.Note=note;segment.Protected=protect;Persist();Changed?.Invoke();
 }finally{gate.Release();}}
 public async Task<string> SavePhotoAsync(byte[] jpeg){await gate.WaitAsync();try{if(!options.PhotoEnabled)throw new InvalidOperationException("请先在设置中开启拍照举证");if(!Ready||FrameAge>3||segment==null)throw new InvalidOperationException("没有实时画面，不能保存过期截图");var path=ArchiveLayout.Checked(DirectoryPath,segment.File+"_"+DateTime.Now.ToString("HHmmssfff")+"_"+Guid.NewGuid().ToString("N")[..6]+".jpg");using(var f=new FileStream(path,FileMode.CreateNew,FileAccess.Write,FileShare.None))await f.WriteAsync(jpeg);segment.Photos.Add(Path.GetFileName(path));Persist();return path;}finally{gate.Release();}}
 public async Task StopAsync(string reason="手动结束"){await gate.WaitAsync();try{await StopCore(reason);}finally{gate.Release();}}
 async Task StopCore(string reason,bool abnormal=false){
  if(proc==null)return;stopping=true;var p=proc;Notify("正在保存录像…");Sound("stop");var interrupted=p.HasExited||abnormal;
  try{
   try{if(!p.HasExited){await p.StandardInput.WriteLineAsync("q");await p.StandardInput.FlushAsync();await p.WaitForExitAsync().WaitAsync(TimeSpan.FromSeconds(15));}}
   catch{interrupted=true;try{if(!p.HasExited)p.Kill(true);await p.WaitForExitAsync();}catch{}}
   try{if(frames!=null)await frames.WaitAsync(TimeSpan.FromSeconds(3));if(errors!=null)await errors.WaitAsync(TimeSpan.FromSeconds(3));}catch{interrupted=true;}
   if(fragmentMode){
    fragmentListener?.Stop(); // Release Accept if camera startup failed before FFmpeg connected.
    if(fragmentReader!=null)await fragmentReader;
   }
   if(continuousMode){
    await RefreshContinuousSegmentsAsync();await RefreshContinuousSegmentsAsync(final:true,exitCode:p.HasExited?p.ExitCode:null,abnormal:interrupted,finalReason:reason);
   }else if(fragmentMode){
    try{await FinishFragmentCaptureAsync(reason,p.HasExited?p.ExitCode:null,interrupted||p.ExitCode!=0);}
    finally{fragmentListener?.Stop();}
   }else{
    segment!.ExitCode=p.HasExited?p.ExitCode:null;segment.ErrorDetail=ErrorTail();segment.EndAt=DateTimeOffset.Now;segment.Reason=reason;segment.State="interrupted";
    try{var r=await Run(Probe,["-v","error","-show_entries","format=duration:stream=codec_type","-of","json",segment.File]);using var j=JsonDocument.Parse(r.Out);var dur=j.RootElement.GetProperty("format").GetProperty("duration").GetString();segment.Duration=double.Parse(dur!,System.Globalization.CultureInfo.InvariantCulture);var streams=j.RootElement.GetProperty("streams").EnumerateArray().Select(s=>s.GetProperty("codec_type").GetString()).ToArray();if(r.Code==0&&p.ExitCode==0&&!interrupted&&segment.Duration>0&&double.IsFinite(segment.Duration)&&File.Exists(segment.File)&&new FileInfo(segment.File).Length>0&&streams.Contains("video")&&!streams.Contains("audio"))segment.State="saved";}
    catch{segment.Reason+="；文件完整性未验证";}
    Persist();
   }
   Notify(segment?.State=="saved"?"已保存；未录制":"录像中断/异常，检查文件");Sound(segment?.State=="saved"?"saved":"error");
  }finally{fragmentListener?.Stop();fragmentListener=null;fragmentFinalizeQueue?.Writer.TryComplete();p.Dispose();proc=null;stopping=false;ReleaseContinuousReservation();continuousMode=false;fragmentMode=false;fragmentReader=null;fragmentFinalizer=null;fragmentFinalizeQueue=null;continuousPattern="";CleanupOverlay();Changed?.Invoke();}
 }
 public static string OverlayText(UserSettings settings,VideoContext context,DateTimeOffset time){
  var lines=new List<string>();
  string Clean(string v)=>Regex.Replace(v??"","[\\x00-\\x1f]"," ");
  void Add(string label,string value){var text=label+Clean(value);if(text.Length>150)text=text[..150]+"…（完整信息见索引）";for(var start=0;start<text.Length;start+=60)lines.Add(text.Substring(start,Math.Min(60,text.Length-start)));}
  if(settings.OverlayTime)Add("时间：",time.ToString("yyyy-MM-dd HH:mm:ss zzz"));
  if(settings.OverlayTracking)Add("物流：",context.Tracking);
  if(settings.OverlayPurchase)Add("采购：",context.Source=="快递单"?"快递单登记（不关联采购单）":context.Purchases.Count==0?"无采购单":string.Join(" / ",context.Purchases.Select(p=>p.Po)));
  if(settings.OverlayOuter)Add("外部：",context.Purchases.Count==0?"未关联":string.Join(" / ",context.Purchases.Select(p=>string.IsNullOrWhiteSpace(p.Outer)?"无外部单号":p.Outer)));
  if(settings.OverlaySku)Add("最近商品：",string.IsNullOrEmpty(context.LastSku)?"尚未确认":context.LastSku);
  if(settings.OverlayQuantity)Add("确认数量：",context.ConfirmedQuantity?.ToString("0.########",System.Globalization.CultureInfo.InvariantCulture)??"尚未确认");
  return lines.Count==0?" ":string.Join('\n',lines);
 }
 async Task UpdateOverlayAsync(){if(watermarkPath=="")return;await VideoOverlay.SendAsync(overlayEndpoint,OverlayText(options,liveContext,DateTimeOffset.Now));lastOverlay=Stopwatch.GetTimestamp();}
 void CleanupOverlay(){overlayEndpoint="";if(watermarkPath=="")return;try{File.Delete(ArchiveLayout.Checked(DirectoryPath,watermarkPath));}catch{}watermarkPath="";}
 void UpdateDiskWarning(long available){var next=WarningFreeBytes>0&&available<=WarningFreeBytes?$"磁盘剩余 {available/1073741824.0:0.00} GB，低于预警阈值，请手动整理（不会自动删除）":"";var newly=Warning==""&&next!="";Warning=next;if(newly)Sound("error");}
 // Keep the preview.4 race fix: health never queues a decision made before first frame.
 public async Task HealthAsync(){
  if(!await gate.WaitAsync(0))return;
  try{
   if(continuousMode)await RefreshContinuousSegmentsAsync();
   if(proc==null||stopping||segment?.State!="recording")return;
   if(proc.HasExited){var code=proc.ExitCode;await StopCore("录像进程意外退出，退出码 "+code,true);Notify("录像异常：录像进程已退出（代码 "+code+"），请复制录像诊断");return;}
   if(FrameAge>8){await StopCore("已开始录像后连续8秒无新画面",true);Notify("录像异常：连续8秒无新画面，请检查相机并复制录像诊断");return;}
   var size=File.Exists(segment.File)?new FileInfo(segment.File).Length:0;
   if(size>lastBytes){lastBytes=size;lastGrowth=Stopwatch.GetTimestamp();}
   else if(Stopwatch.GetElapsedTime(lastGrowth).TotalSeconds>15){await StopCore("15秒录像文件未增长，请检查磁盘",true);Notify("录像异常：15秒文件未增长，请检查磁盘");return;}
   long available;
   try{available=FreeSpace(DirectoryPath);}catch(Exception ex){await StopCore("无法检查磁盘剩余空间："+ex.Message,true);Notify("录像已停：磁盘状态不可用，请检查目录");return;}
   if(available<=MinFreeBytes){await StopCore("磁盘剩余达到自定义停止阈值");Notify("已达到磁盘停止阈值；"+(segment.State=="saved"?"本段已保存，停止新录像":"本段异常，请核对文件"));Sound("error");return;}
   UpdateDiskWarning(available);
   if(fragmentMode&&fragmentFailure!=null){await StopCore("连续分段读取失败："+fragmentFailure.Message,true);Notify("录像异常：连续分段读取失败，请复制录像诊断");return;}
   var limit=continuousMode||fragmentMode?"":SegmentLimitReason(MaxSegmentBytes,MaxSegmentSeconds,size,segment.FirstFrameAt is DateTimeOffset first?(DateTimeOffset.Now-first).TotalSeconds:0);
   if(limit!=""){await RolloverCore(limit);return;}
   if(lastOverlay==0||Stopwatch.GetElapsedTime(lastOverlay).TotalSeconds>=1){try{await UpdateOverlayAsync();}catch(Exception ex){await StopCore("业务叠字更新失败："+ex.Message,true);Notify("录像已停：叠字更新失败，请复制录像诊断");}}
  }finally{gate.Release();}
 }
 public void SimulateWorkerFailureForTest(){proc?.Kill(true);}
 public async ValueTask DisposeAsync(){await StopAsync("退出程序");job.Dispose();}
}

// FFmpeg writes a fragmented MP4 stream. Forward only complete moof/mdat pairs.
static class FragmentedMp4Reader {
 public static async Task ReadAsync(Stream input,Func<byte[],byte[],double,double,Task> fragment){
  var pending=new List<byte>();byte[]? header=null;byte[]? moof=null;double timescale=0;
  var buffer=new byte[64*1024];
  while(true){
   var read=await input.ReadAsync(buffer.AsMemory());
   if(read==0){
    if(pending.Count!=0||moof!=null)throw new EndOfStreamException("连续采集在完整视频片段之前结束");
    return;
   }
   if(pending.Count+read>8*1024*1024)throw new IOException("连续采集单次MP4盒子过大");
   pending.AddRange(buffer.AsSpan(0,read).ToArray());
   while(TryBox(pending,out var type,out var box)){
    if(type is "ftyp" or "moov" or "free" or "styp"){
     header??=Array.Empty<byte>();header=Combine(header,box);if(type=="moov")timescale=FragmentTiming.TimeScale(header);
    }else if(type=="moof")moof=box;
    else if(type=="mdat"&&moof!=null){
     if(header==null||timescale<=0)throw new IOException("连续采集缺少可用MP4头或时间基");
     var timing=FragmentTiming.Parse(moof,timescale);
     await fragment(header,Combine(moof,box),timing.Start,timing.Duration);moof=null;
    }
   }
  }
 }
 static byte[] Combine(byte[] a,byte[] b){var result=new byte[a.Length+b.Length];Buffer.BlockCopy(a,0,result,0,a.Length);Buffer.BlockCopy(b,0,result,a.Length,b.Length);return result;}
 static bool TryBox(List<byte> data,out string type,out byte[] box){
  type="";box=Array.Empty<byte>();if(data.Count<8)return false;
  var size=Read32(data,0);var header=8;ulong length=size;
  if(size==1){if(data.Count<16)return false;length=Read64(data,8);header=16;}
  if(size==0)return false;
  if(length<(ulong)header||length>int.MaxValue)return false;if(data.Count<(long)length)return false;
  type=System.Text.Encoding.ASCII.GetString(data.GetRange(4,4).ToArray());box=data.GetRange(0,(int)length).ToArray();data.RemoveRange(0,(int)length);return true;
 }
 static uint Read32(IReadOnlyList<byte> data,int offset)=>(uint)data[offset]<<24|(uint)data[offset+1]<<16|(uint)data[offset+2]<<8|data[offset+3];
 static ulong Read64(IReadOnlyList<byte> data,int offset)=>(ulong)Read32(data,offset)<<32|Read32(data,offset+4);
}

static class FragmentTiming {
 public readonly record struct Result(double Start,double Duration);
 public static double TimeScale(byte[] header){
  foreach(var box in Boxes(header,0,header.Length))if(box.Type=="moov")foreach(var nested in Boxes(header,box.Payload,box.End))if(nested.Type=="trak")foreach(var track in Boxes(header,nested.Payload,nested.End))if(track.Type=="mdia")foreach(var media in Boxes(header,track.Payload,track.End))if(media.Type=="mdhd"){
   var version=header[media.Payload];var offset=version==1?media.Payload+20:media.Payload+12;return Read32(header,offset);
  }
  return 0;
 }
 public static Result Parse(byte[] moof,double timescale){
  uint runFlags=0,runCount=0,defaultDuration=0;
  foreach(var parent in Boxes(moof,0,moof.Length))if(parent.Type=="moof")foreach(var box in Boxes(moof,parent.Payload,parent.End))if(box.Type=="traf"){
   ulong start=0;var duration=0UL;var hasRun=false;
   foreach(var child in Boxes(moof,box.Payload,box.End)){
    if(child.Type=="tfhd"){
     var flags=Read24(moof,child.Payload+1);var at=child.Payload+4;at+=4;if((flags&1)!=0)at+=8;if((flags&2)!=0)at+=4;if((flags&8)!=0)defaultDuration=Read32(moof,at);
    }else if(child.Type=="tfdt"){
     var version=moof[child.Payload];start=version==1?Read64(moof,child.Payload+4):Read32(moof,child.Payload+4);
    }else if(child.Type=="trun"){
     hasRun=true;var flags=Read24(moof,child.Payload+1);runFlags=flags;var at=child.Payload+4;var count=Read32(moof,at);runCount=count;at+=4;
     if((flags&1)!=0)at+=4;if((flags&4)!=0)at+=4;
     for(var i=0;i<count;i++){if((flags&0x100)!=0){duration+=Read32(moof,at);at+=4;}else if(defaultDuration!=0)duration+=defaultDuration;if((flags&0x200)!=0)at+=4;if((flags&0x400)!=0)at+=4;if((flags&0x800)!=0)at+=4;}
    }
   }
   if(hasRun&&duration>0)return new(start/timescale,duration/timescale);
  }
  throw new IOException($"连续采集片段没有可核验的帧时长（timescale={timescale},flags=0x{runFlags:X},count={runCount},default={defaultDuration}）");
 }
 readonly record struct Box(string Type,int Payload,int End);
 static IEnumerable<Box> Boxes(byte[] data,int start,int end){
  for(var at=start;at+8<=end;){var size=Read32(data,at);var header=8;ulong length=size;if(size==1){if(at+16>end)yield break;length=Read64(data,at+8);header=16;}if(length<(ulong)header||length>int.MaxValue||at+(long)length>end)yield break;yield return new(System.Text.Encoding.ASCII.GetString(data,at+4,4),at+header,at+(int)length);at+=(int)length;}
 }
 static uint Read32(byte[] d,int o)=>(uint)d[o]<<24|(uint)d[o+1]<<16|(uint)d[o+2]<<8|d[o+3];
 static ulong Read64(byte[] d,int o)=>(ulong)Read32(d,o)<<32|Read32(d,o+4);
 static uint Read24(byte[] d,int o)=>(uint)d[o]<<16|(uint)d[o+1]<<8|d[o+2];
}

public sealed record CameraMode(string Format,int Width,int Height,double Fps){
 public override string ToString()=>$"{Width}x{Height} / {Format.ToUpperInvariant()} / {Fps}fps";
 public void VerifyInput(string line){
  var m=Regex.Match(line,@"Video:.*?\b(\d{1,5})x(\d{1,5})\b.*?\b([\d.]+) fps\b");
  if(!m.Success||int.Parse(m.Groups[1].Value)!=Width||int.Parse(m.Groups[2].Value)!=Height||!double.TryParse(m.Groups[3].Value,System.Globalization.NumberStyles.Float,System.Globalization.CultureInfo.InvariantCulture,out var rate)||Math.Abs(rate-Fps)>0.005)
   throw new IOException("实际输入流与所选录像档位不一致，已停止，未假报就绪："+line);
 }
 public static List<CameraMode> Parse(string output){
  var result=new List<CameraMode>();
  foreach(Match m in Regex.Matches(output,@"(?:vcodec|pixel_format)=(\w+)\s+min s=(\d+)x(\d+) fps=([\d.]+) max s=(\d+)x(\d+) fps=([\d.]+)")){
   var format=m.Groups[1].Value;if(!UserSettings.ValidCaptureFormat(format))continue;
   if(!double.TryParse(m.Groups[4].Value,System.Globalization.NumberStyles.Float,System.Globalization.CultureInfo.InvariantCulture,out var min)||!double.TryParse(m.Groups[7].Value,System.Globalization.NumberStyles.Float,System.Globalization.CultureInfo.InvariantCulture,out var max)||min<=0||max<min)continue;
   if(!int.TryParse(m.Groups[2].Value,out var w1)||!int.TryParse(m.Groups[3].Value,out var h1)||!int.TryParse(m.Groups[5].Value,out var w2)||!int.TryParse(m.Groups[6].Value,out var h2))continue;
   // Only reported endpoint sizes; no made-up intermediate resolutions.
   // Preserve fractional/low-fps modes (e.g. 4K 7.5fps or 29.97fps).
   foreach(var (w,h) in new[]{(w1,h1),(w2,h2)})
    foreach(var fps in new[]{min,max,5,10,15,20,23.976,24,25,29.97,30,50,59.94,60,90,120,144,240})
     if(UserSettings.ValidSize(w,h)&&double.IsFinite(fps)&&fps>=1&&fps<=240&&fps>=min&&fps<=max)result.Add(new(format,w,h,fps));
  }
  return result.Distinct().OrderBy(m=>m.Width*m.Height).ThenBy(m=>m.Fps).ThenBy(m=>m.Format).ToList();
 }
 public static CameraMode Choose(IEnumerable<CameraMode> modes,string resolution,double fps,string format="auto"){
  var size=resolution.Split('x');var width=int.Parse(size[0]);var height=int.Parse(size[1]);
  var candidates=modes.Where(m=>m.Width==width&&m.Height==height&&Math.Abs(m.Fps-fps)<0.00001&&(format=="auto"||m.Format==format)).ToList();
  if(candidates.Count==0)throw new IOException("设备未报告所选分辨率、帧率与格式的组合，请重新检测兼容模式并选择；不会自动降档或假报就绪");
  return candidates.OrderBy(m=>m.Format=="mjpeg"?0:1).First();
 }
}
