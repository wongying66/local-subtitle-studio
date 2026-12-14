// Native AppKit window using the system WebKit. No browser or terminal needed.
ObjC.import('Cocoa');
ObjC.import('WebKit');
var win, web, windowDelegate, app;
function run(argv) {
    var address=String(argv[0]);
    if (!/^http:\/\/127\.0\.0\.1:\d{1,5}$/.test(address)) throw Error('Invalid local address');
    app=$.NSApplication.sharedApplication;
    app.setActivationPolicy($.NSApplicationActivationPolicyRegular);
    // Explicit Objective-C signatures avoid JXA's unavailable protocol metadata.
    console.log('window: registering close callback');
    ObjC.registerSubclass({name:'LSSWindowDelegate',superclass:'NSObject',methods:{
        'windowWillClose:':{types:['void',['id']],implementation:function(notification){app.terminate(null);}}
    }});
    console.log('window: creating menu');
    var menu=$.NSMenu.alloc.init;
    var item=$.NSMenuItem.alloc.init;
    menu.addItem(item);
    var sub=$.NSMenu.alloc.initWithTitle('Local Subtitle Studio');
    sub.addItem($.NSMenuItem.alloc.initWithTitleActionKeyEquivalent('退出字幕工作台','terminate:','q'));
    item.submenu=sub;app.mainMenu=menu;
    var editItem=$.NSMenuItem.alloc.init;
    menu.addItem(editItem);
    var editMenu=$.NSMenu.alloc.initWithTitle('编辑');
    [['撤销','undo:','z'],['剪切','cut:','x'],['复制','copy:','c'],['粘贴','paste:','v'],['全选','selectAll:','a']].forEach(function(t){editMenu.addItem($.NSMenuItem.alloc.initWithTitleActionKeyEquivalent(t[0],t[1],t[2]));});
    editItem.submenu=editMenu;
    console.log('window: creating AppKit window');
    var screen=$.NSScreen.mainScreen.visibleFrame;
    var w=Math.min(1080,screen.size.width-60),h=Math.min(840,screen.size.height-60);
    var rect=$.NSMakeRect(0,0,w,h);
    var style=$.NSWindowStyleMaskTitled|$.NSWindowStyleMaskClosable|$.NSWindowStyleMaskMiniaturizable|$.NSWindowStyleMaskResizable;
    win=$.NSWindow.alloc.initWithContentRectStyleMaskBackingDefer(rect,style,$.NSBackingStoreBuffered,false);
    win.releasedWhenClosed=false;win.title='Local Subtitle Studio · 本地字幕工作台';
    win.minSize=$.NSMakeSize(480,420);
    windowDelegate=$.LSSWindowDelegate.alloc.init;win.delegate=windowDelegate;
    var config=$.WKWebViewConfiguration.alloc.init;
    console.log('window: creating WebKit view');
    web=$.WKWebView.alloc.initWithFrameConfiguration(rect,config);
    web.autoresizingMask=$.NSViewWidthSizable|$.NSViewHeightSizable;
    win.contentView=web;
    web.loadRequest($.NSURLRequest.requestWithURL($.NSURL.URLWithString(address)));
    win.center;win.makeKeyAndOrderFront(null);
    app.activateIgnoringOtherApps(true);
    console.log('window: ready');
    app.run;
}
