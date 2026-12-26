<!-- header.tpl -->
<header>
    <img src="{{base_path}}/static/images/logo-seuss.png" alt="SEUSS" id="logo">
    <h1>{{title}}</h1>
    <span class="instance-label instance-{{get('instance_mode','unknown')}}">{{get('instance_label','SEUSS')}}</span>
    <nav>
        <ul>
            <li><a href="{{base_path}}/">[ Status ]</a></li>
            <li><a href="{{base_path}}/logview">[ Log View ]</a></li>
            <li><a href="{{base_path}}/stats">[ Statistics ]</a></li>
            <li><a href="{{base_path}}/editor">[ Config Editor ]</a></li>
            <!-- Fügen Sie weitere Links nach Bedarf hinzu -->
        </ul>
    </nav>
    <button onclick="toggleDarkMode()">[ Toggle Dark Mode ]</button>
</header>
