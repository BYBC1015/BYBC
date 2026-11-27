package xyz.baicang.codexhub;

import android.app.Activity;
import android.app.AlertDialog;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.os.Handler;
import android.os.Looper;
import android.text.Editable;
import android.text.InputType;
import android.text.TextWatcher;
import android.view.Gravity;
import android.view.View;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;
import java.util.ArrayList;
import java.util.concurrent.Executor;

/** Direct model conversations use the account API and their own private draft, independent of projects. */
final class NativeInstantChat extends LinearLayout {
    interface CurrentScreen { boolean visible(); }
    private static final String API="api/instant-chat";
    private static final int TEXT=0xffe8eceb, MUTED=0xffadbac0, ACCENT=0xffddcbb0, SURFACE=0xff293037;
    private static final String[] EFFORTS={"low","medium","high","xhigh","max"};
    private final Activity activity;
    private final NativeHubStore store;
    private final NativeHubState.Ticket identity;
    private final String cookies, draftKey;
    private final Executor network;
    private final CurrentScreen current;
    private final Runnable expired;
    private final Handler ui=new Handler(Looper.getMainLooper());
    private final ScrollView scroll;
    private final LinearLayout feed;
    private final EditText input;
    private final Button model,send;
    private final TextView note;
    private final JSONObject draft;
    private JSONArray choices=new JSONArray(),turns=new JSONArray();
    private String csrf;
    private boolean ready,loading,sending,checking;
    private long retryMillis=1500;
    private final Runnable tick=()->{if(ready)checkReceipt();else refresh();};

    NativeInstantChat(Activity activity,NativeHubStore store,NativeHubState.Ticket identity,String cookies,
                      String csrf,Executor network,CurrentScreen current,Runnable expired) {
        super(activity);
        this.activity=activity;this.store=store;this.identity=identity;this.cookies=cookies;this.csrf=csrf;
        this.network=network;this.current=current;this.expired=expired;
        draftKey="instant-draft:"+identity.userScope();draft=store.read(draftKey);
        setOrientation(VERTICAL);setPadding(dp(12),0,dp(12),dp(8));
        scroll=new ScrollView(activity);scroll.setFillViewport(true);feed=new LinearLayout(activity);
        feed.setOrientation(VERTICAL);feed.setPadding(dp(4),dp(12),dp(4),dp(12));scroll.addView(feed);
        addView(scroll,new LayoutParams(-1,0,1));
        note=label("",13,MUTED);note.setPadding(dp(6),0,dp(6),dp(4));addView(note);
        LinearLayout box=new LinearLayout(activity);box.setPadding(dp(12),dp(6),dp(8),dp(6));box.setOrientation(VERTICAL);box.setBackground(round(SURFACE,22));addView(box);
        input=new EditText(activity);input.setInputType(InputType.TYPE_CLASS_TEXT|InputType.TYPE_TEXT_FLAG_MULTI_LINE|InputType.TYPE_TEXT_FLAG_CAP_SENTENCES);
        input.setMinLines(1);input.setMaxLines(5);input.setTextSize(16);input.setTextColor(TEXT);input.setHintTextColor(MUTED);
        input.setBackgroundColor(Color.TRANSPARENT);input.setHint("发消息…");input.setText(draft.optString("text"));box.addView(input);
        LinearLayout actions=new LinearLayout(activity);actions.setGravity(Gravity.END|Gravity.CENTER_VERTICAL);box.addView(actions);
        model=new Button(activity);model.setAllCaps(false);model.setTextColor(ACCENT);model.setBackgroundColor(Color.TRANSPARENT);model.setOnClickListener(v->choose());actions.addView(model);
        send=new Button(activity);send.setText("↑");send.setTextSize(23);send.setTextColor(0xff201f1d);send.setPadding(0,0,0,0);
        send.setBackground(round(ACCENT,24));send.setContentDescription("发送即时消息");send.setOnClickListener(v->send());actions.addView(send,new LayoutParams(dp(46),dp(46)));
        input.addTextChangedListener(new TextWatcher(){
            public void beforeTextChanged(CharSequence s,int start,int count,int after){}
            public void onTextChanged(CharSequence s,int start,int before,int count){set(draft,"text",s.toString());persist();controls();}
            public void afterTextChanged(Editable s){}
        });
        JSONObject cache=store.cache(identity.cacheScope(),"instant-home");
        if(cache!=null&&cache.optJSONArray("turns")!=null)turns=cache.optJSONArray("turns");
        display(true);controls();note.setOnClickListener(v->{if(!ready)refresh();});
    }
    private int dp(int n){return Math.round(n*getResources().getDisplayMetrics().density);}
    private GradientDrawable round(int color,int radius){GradientDrawable d=new GradientDrawable();d.setColor(color);d.setCornerRadius(dp(radius));return d;}
    private TextView label(String text,int size,int color){TextView v=new TextView(activity);v.setText(text);v.setTextSize(size);v.setTextColor(color);return v;}
    private static void set(JSONObject target,String key,Object value){try{target.put(key,value);}catch(JSONException invalid){throw new IllegalArgumentException(invalid);}}
    private static JSONObject object(Object... fields){JSONObject result=new JSONObject();for(int i=0;i<fields.length;i+=2)set(result,(String)fields[i],fields[i+1]);return result;}
    private void persist(){store.put(draftKey,draft);}
    private boolean visible(){return isAttachedToWindow()&&current.visible();}
    @Override protected void onAttachedToWindow(){
        super.onAttachedToWindow();
        store.warm(identity.cacheScope(),()->post(()->{
            JSONObject cached=store.cache(identity.cacheScope(),"instant-home");
            if(!ready&&isAttachedToWindow()&&cached!=null&&cached.optJSONArray("turns")!=null){turns=cached.optJSONArray("turns");display(true);}
        }));
        post(this::refresh);
    }
    void connected(String token){csrf=token;refresh();}
    @Override protected void onDetachedFromWindow(){ui.removeCallbacks(tick);super.onDetachedFromWindow();}
    private interface Result {void finish(JSONObject body,int status,String message);}
    private void request(String path,String method,JSONObject data,Result done){
        String token=csrf;
        network.execute(()->{
            try{
                NativeHubApi.Reply response=NativeHubApi.json(identity.endpoint,path,method,data,cookies,token);
                ui.post(()->{if(isAttachedToWindow())done.finish(response.body,200,"");});
            }catch(Exception error){
                int code=error instanceof NativeHubApi.ApiError?((NativeHubApi.ApiError)error).status:0;
                String message=code==0?"暂时无法连接 Hub，草稿已保存在本机。":error.getMessage();
                ui.post(()->{if(!isAttachedToWindow())return;if(code==401&&visible()){expired.run();return;}done.finish(null,code,message);});
            }
        });
    }
    void refresh(){
        if(!visible()||loading||sending||checking)return;
        loading=true;String room=draft.optString("room");
        request(API+(room.isEmpty()?"":"?room="+room),"GET",null,(body,status,error)->{
            loading=false;
            if(body==null){ready=false;note.setText(error+" 点此重新连接。");controls();backoff();return;}
            if(!identity.user.equals(body.optString("viewer"))){ready=false;controls();return;}
            csrf=body.optString("csrf",csrf);adopt(body);
            if(room.isEmpty())set(draft,"room",body.isNull("room")?NativeHubState.requestKey():body.optString("room"));
            turns=body.optJSONArray("turns");if(turns==null)turns=new JSONArray();
            ready=true;retryMillis=1100;note.setText("");boolean settled=false;
            for(int i=0;i<turns.length();i++){JSONObject turn=turns.optJSONObject(i);if(turn==null)continue;
                JSONObject pending=draft.optJSONObject("pending");
                if(pending!=null&&pending.optString("request_key").equals(turn.optString("request_key"))){acknowledge(turn);settled=true;}
                else if(!settled&&pending==null&&"running".equals(turn.optString("state")))set(draft,"pending",object("request_key",turn.optString("request_key"),"room",room));
            }
            persist();cache();display(true);controls();schedule();
        });
    }
    private void adopt(JSONObject prefs){
        choices=prefs.optJSONArray("choices");if(choices==null)choices=new JSONArray();
        String preset=prefs.optString("default_choice")+"/"+prefs.optString("default_effort");
        if(!preset.equals(draft.optString("preset"))||selected()==null){
            set(draft,"choice",prefs.optString("default_choice"));set(draft,"effort",prefs.optString("default_effort","medium"));set(draft,"preset",preset);
        }
    }
    private JSONObject selected(){for(int i=0;i<choices.length();i++){JSONObject x=choices.optJSONObject(i);if(x!=null&&x.optString("id").equals(draft.optString("choice")))return x;}return null;}
    private void controls(){
        JSONObject item=selected();String strength=draft.optString("effort","medium");
        model.setText(item==null?"模型 ▾":item.optString("label")+("openai".equals(item.optString("provider"))?" · "+strength:"")+" ▾");
        model.setEnabled(item!=null);
        boolean enabled=ready&&!sending&&!draft.has("pending")&&!input.getText().toString().trim().isEmpty();
        send.setEnabled(enabled);send.setAlpha(enabled?1f:.48f);
    }
    private void display(boolean initial){
        boolean bottom=initial||!scroll.canScrollVertically(1);int before=scroll.getScrollY();
        feed.removeAllViews();feed.setGravity(turns.length()==0?Gravity.CENTER:Gravity.TOP);
        if(turns.length()==0){TextView empty=label("想聊点什么？",24,TEXT);empty.setTypeface(null,Typeface.BOLD);feed.addView(empty);}
        for(int i=0;i<turns.length();i++){
            JSONObject turn=turns.optJSONObject(i);if(turn==null)continue;
            TextView question=label(turn.optString("question"),16,TEXT);question.setTextIsSelectable(true);question.setPadding(dp(12),dp(8),dp(12),dp(8));question.setBackground(round(SURFACE,15));
            LayoutParams qp=new LayoutParams(-2,-2);qp.gravity=Gravity.END;qp.bottomMargin=dp(10);feed.addView(question,qp);
            feed.addView(label(turn.optString("model"),12,ACCENT));
            String answer=turn.optString("answer");
            TextView reply=label(answer.isEmpty()&&"running".equals(turn.optString("state"))?"正在回复…":answer,16,TEXT);
            reply.setTextIsSelectable(true);reply.setPadding(0,dp(4),0,dp(16));feed.addView(reply);
            if(!turn.optString("error").isEmpty())feed.addView(label(turn.optString("error"),13,MUTED));
        }
        scroll.post(()->scroll.scrollTo(0,bottom?feed.getHeight():before));
    }
    private void cache(){store.cache(identity.cacheScope(),"instant-home",object("turns",turns));}
    private void choose(){
        JSONObject item=selected();if(item==null)return;
        ArrayList<String> rows=new ArrayList<>();
        for(int i=0;i<choices.length();i++){JSONObject x=choices.optJSONObject(i);rows.add((x.optString("id").equals(draft.optString("choice"))?"✓  ":"")+x.optString("label")+(x.optBoolean("ready")?"":" · 待配置"));}
        boolean gpt=item.optString("provider").equals("openai");
        if(gpt)rows.add("思考强度 · "+draft.optString("effort"));rows.add("聊天预设");
        new AlertDialog.Builder(activity).setTitle("当前对话的模型").setItems(rows.toArray(new String[0]),(dialog,index)->{
            if(index<choices.length()){set(draft,"choice",choices.optJSONObject(index).optString("id"));persist();controls();}
            else if(gpt&&index==choices.length()){
                new AlertDialog.Builder(activity).setTitle("思考强度").setItems(EFFORTS,(d,j)->{set(draft,"effort",EFFORTS[j]);persist();controls();}).show();
            }else preferences();
        }).show();
    }
    private void preferences(){
        EditText key=new EditText(activity);key.setHint("更换 API 密钥（可选）");key.setSingleLine(true);key.setSaveEnabled(false);
        key.setInputType(InputType.TYPE_CLASS_TEXT|InputType.TYPE_TEXT_VARIATION_PASSWORD);
        LinearLayout form=new LinearLayout(activity);form.setPadding(dp(20),dp(8),dp(20),dp(8));form.addView(key,new LayoutParams(-1,-2));
        new AlertDialog.Builder(activity).setTitle("保存为默认模型").setMessage(model.getText()).setView(form)
                .setNegativeButton("取消",null).setPositiveButton("保存",(d,w)->{
                    JSONObject prefs=object("choice",draft.optString("choice"),"effort",draft.optString("effort"),"api_key",key.getText().toString().trim());key.setText("");
                    request(API+"/preferences","PUT",prefs,(body,code,error)->{if(body==null)note.setText(error);else{adopt(body);persist();controls();note.setText("预设已保存。");}});
                }).show();
    }
    private void send(){
        if(!send.isEnabled())return;
        JSONObject item=selected();if(item==null||!item.optBoolean("ready")){preferences();return;}
        String room=draft.optString("room"), text=input.getText().toString().trim(), choice=item.optString("id");
        String effort="openai".equals(item.optString("provider"))?draft.optString("effort","medium"):"";
        JSONObject prior=draft.optJSONObject("retry");
        String id=prior!=null&&room.equals(prior.optString("room"))&&text.equals(prior.optString("text"))&&choice.equals(prior.optString("choice"))&&effort.equals(prior.optString("effort"))?prior.optString("request_key"):NativeHubState.requestKey();
        JSONObject envelope=object("room",room,"request_key",id,"text",text,"choice",choice,"effort",effort);
        set(draft,"pending",envelope);draft.remove("retry");
        if(!store.putDurable(draftKey,draft)){draft.remove("pending");note.setText("无法保存发送记录，请稍后重试。");return;}
        sending=true;controls();note.setText("正在发送…");
        request(API+"/turns","POST",envelope,(body,code,error)->{
            sending=false;
            if(body!=null)receive(body.optJSONObject("turn"));
            else{
                note.setText(error);
                if(code>=400&&code<500){draft.remove("pending");set(draft,"retry",envelope);persist();}
                if(code==409||code==403)refresh();
            }
            controls();schedule();
        });
    }
    private void acknowledge(JSONObject turn){
        JSONObject pending=draft.optJSONObject("pending");if(pending==null||!pending.optString("request_key").equals(turn.optString("request_key")))return;
        if(pending.has("text")&&input.getText().toString().trim().equals(pending.optString("text")))input.setText("");
        if(!"running".equals(turn.optString("state"))){draft.remove("pending");draft.remove("retry");}
    }
    private void receive(JSONObject turn){
        if(turn==null)return;
        int pos=turns.length();for(int i=0;i<turns.length();i++)if(turn.optString("request_key").equals(turns.optJSONObject(i).optString("request_key"))){pos=i;break;}
        boolean changed=pos==turns.length()||!turn.toString().equals(turns.optJSONObject(pos).toString());
        try{turns.put(pos,turn);}catch(JSONException invalid){return;}
        acknowledge(turn);persist();note.setText(turn.optString("error"));
        if(changed){display(false);if(!"running".equals(turn.optString("state")))cache();}
    }
    private void schedule(){
        ui.removeCallbacks(tick);
        if(visible()&&!sending&&(!ready||draft.has("pending")))ui.postDelayed(tick,retryMillis);
    }
    private void backoff(){schedule();retryMillis=Math.min(30000,retryMillis*2);}
    private void checkReceipt(){
        JSONObject pending=draft.optJSONObject("pending");if(!visible()||pending==null||checking||sending)return;
        checking=true;request(API+"/turns/"+pending.optString("request_key"),"GET",null,(body,code,error)->{
            checking=false;
            if(body!=null){retryMillis=1100;receive(body.optJSONObject("turn"));}
            else if(code==404){set(draft,"retry",pending);draft.remove("pending");persist();note.setText("尚未收到这条消息，可以再次发送。");}
            else {note.setText(error);controls();backoff();return;}
            controls();schedule();
        });
    }
}
